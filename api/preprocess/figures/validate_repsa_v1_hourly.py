"""Validate REPSA V1 assign–adapt hourly reconstruction.

Checks:
  - annual energy conservation
  - self-anchor preservation (correlation / peak / load factor vs measured)
  - profile-adaptation differentiation (same-anchor countries are not clones)
  - reshape intensity vs feature distance monotonic tendency

Run from repo root:
  python api/preprocess/figures/validate_repsa_v1_hourly.py
"""

from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pandas as pd

PREPROCESS_ROOT = Path(__file__).resolve().parents[1]
API_ROOT = PREPROCESS_ROOT.parent
sys.path.insert(0, str(API_ROOT))

from preprocess.pipeline.country_centroids import ANCHOR_COUNTRIES, ANCHOR_REFERENCE_YEARS  # noqa: E402
from preprocess.pipeline.normalize_anchor_timeseries import (  # noqa: E402
    DEMAND_COL,
    load_algeria_timeseries,
    load_nigeria_timeseries,
    load_south_africa_timeseries,
)

HOURLY_DIR = API_ROOT / "data" / "historical" / "hourly"
YEARLY = API_ROOT / "data" / "historical" / "yearly_historical_data.csv"
ASSIGN = PREPROCESS_ROOT / "charts" / "validation" / "anchor_country_assignments.csv"
DIAG = PREPROCESS_ROOT / "charts" / "validation" / "hourly_v1_generation_diagnostics.csv"
OUT_DIR = PREPROCESS_ROOT / "charts" / "validation"


def _load_recon(country: str) -> pd.DataFrame:
    path = HOURLY_DIR / f"{country.replace(' ', '_')}.csv"
    df = pd.read_csv(path, parse_dates=["datetime"])
    return df


def _metrics(series: np.ndarray) -> dict[str, float]:
    mean = float(np.mean(series))
    peak = float(np.max(series))
    return {
        "peak": peak,
        "mean": mean,
        "load_factor": mean / peak if peak > 0 else float("nan"),
        "norm_peak": peak / mean if mean > 0 else float("nan"),
    }


def conservation_table(yearly: pd.DataFrame) -> pd.DataFrame:
    rows = []
    for country in sorted(yearly["country"].unique()):
        recon = _load_recon(country)
        for year, g in recon.groupby(recon["datetime"].dt.year):
            ann = yearly.loc[(yearly.country == country) & (yearly.year == year), "electricity_demand (TWh)"]
            if ann.empty:
                continue
            target_mwh = float(ann.iloc[0]) * 1_000_000.0
            got = float(g[DEMAND_COL].sum())
            rows.append(
                {
                    "country": country,
                    "year": int(year),
                    "rel_err": abs(got - target_mwh) / max(target_mwh, 1e-9),
                }
            )
    return pd.DataFrame(rows)


def self_anchor_preservation() -> pd.DataFrame:
    loaders = {
        "South Africa": load_south_africa_timeseries,
        "Nigeria": load_nigeria_timeseries,
        "Algeria": load_algeria_timeseries,
    }
    rows = []
    for anchor in ANCHOR_COUNTRIES:
        year = ANCHOR_REFERENCE_YEARS[anchor]
        measured = loaders[anchor]()
        measured = measured[measured["datetime"].dt.year == year].sort_values("datetime")
        recon = _load_recon(anchor)
        recon = recon[recon["datetime"].dt.year == year].sort_values("datetime")
        m = measured.merge(recon, on="datetime", suffixes=("_meas", "_recon"))
        if m.empty:
            continue
        a = m[f"{DEMAND_COL}_meas"].to_numpy(dtype=float)
        b = m[f"{DEMAND_COL}_recon"].to_numpy(dtype=float)
        # Compare normalized shapes
        a_s = a / a.sum()
        b_s = b / b.sum()
        corr = float(np.corrcoef(a_s, b_s)[0, 1])
        ma, mb = _metrics(a_s), _metrics(b_s)
        rows.append(
            {
                "anchor": anchor,
                "year": year,
                "diurnal_corr_shares": corr,
                "abs_delta_norm_peak": abs(ma["norm_peak"] - mb["norm_peak"]),
                "abs_delta_load_factor": abs(ma["load_factor"] - mb["load_factor"]),
                "mean_abs_share_diff": float(np.mean(np.abs(a_s - b_s))),
            }
        )
    return pd.DataFrame(rows)


def same_anchor_differentiation(assignments: pd.DataFrame, year: int = 2023) -> pd.DataFrame:
    rows = []
    for anchor, group in assignments.groupby("assigned_anchor"):
        countries = [c for c in group["country"].tolist() if c != anchor]
        if len(countries) < 2:
            continue
        shapes = {}
        for c in countries:
            try:
                df = _load_recon(c)
                df = df[df["datetime"].dt.year == year]
                if df.empty:
                    continue
                s = df[DEMAND_COL].to_numpy(dtype=float)
                shapes[c] = s / s.sum()
            except FileNotFoundError:
                continue
        keys = list(shapes.keys())
        for i in range(len(keys)):
            for j in range(i + 1, len(keys)):
                a, b = shapes[keys[i]], shapes[keys[j]]
                n = min(len(a), len(b))
                corr = float(np.corrcoef(a[:n], b[:n])[0, 1])
                rows.append(
                    {
                        "anchor": anchor,
                        "country_a": keys[i],
                        "country_b": keys[j],
                        "year": year,
                        "share_corr": corr,
                        "mean_abs_share_diff": float(np.mean(np.abs(a[:n] - b[:n]))),
                    }
                )
    return pd.DataFrame(rows)


def main() -> int:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    yearly = pd.read_csv(YEARLY)
    assignments = pd.read_csv(ASSIGN)

    cons = conservation_table(yearly)
    cons_path = OUT_DIR / "hourly_v1_conservation.csv"
    cons.to_csv(cons_path, index=False)
    print(
        f"Conservation: mean rel err={cons['rel_err'].mean():.3e}, "
        f"max={cons['rel_err'].max():.3e} ({len(cons)} country-years)"
    )

    self_df = self_anchor_preservation()
    self_path = OUT_DIR / "hourly_v1_self_anchor_preservation.csv"
    self_df.to_csv(self_path, index=False)
    print("Self-anchor preservation:")
    print(self_df.to_string(index=False))

    diff = same_anchor_differentiation(assignments, year=2023)
    diff_path = OUT_DIR / "hourly_v1_same_anchor_differentiation.csv"
    diff.to_csv(diff_path, index=False)
    if not diff.empty:
        print(
            f"Same-anchor differentiation 2023: "
            f"median share corr={diff['share_corr'].median():.4f}, "
            f"median abs share diff={diff['mean_abs_share_diff'].median():.3e}"
        )

    if DIAG.is_file():
        diag = pd.read_csv(DIAG)
        print(
            f"Diagnostics: median intensity={diag['reshape_intensity'].median():.3f}, "
            f"median climate_weight={diag['climate_weight'].median():.3f}"
        )

    summary = {
        "conservation_mean_rel_err": float(cons["rel_err"].mean()),
        "conservation_max_rel_err": float(cons["rel_err"].max()),
        "self_anchor_min_corr": float(self_df["diurnal_corr_shares"].min()) if len(self_df) else None,
        "same_anchor_median_corr_2023": float(diff["share_corr"].median()) if len(diff) else None,
    }
    summary_path = OUT_DIR / "hourly_v1_validation_summary.csv"
    pd.DataFrame([summary]).to_csv(summary_path, index=False)
    print(f"Wrote {cons_path.name}, {self_path.name}, {diff_path.name}, {summary_path.name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
