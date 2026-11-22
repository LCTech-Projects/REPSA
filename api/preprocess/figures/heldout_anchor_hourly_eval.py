"""Leave-one-anchor-out held-out hourly evaluation for REPSA V1 assign–adapt.

For each reference profile (truth country / reference year), rebuild that year
using every other anchor as donor, with and without profile adaptation, then
score against measured/documented truth:

  - peak MAPE
  - load-factor absolute difference
  - diurnal Pearson r (mean-by-hour profiles)
  - monthly / seasonal Pearson r (month energy shares)
  - full-year hourly Pearson r

Weather coefficients are calibrated fold-wise: for held-out target T, OLS / floor
selection uses only donor-side anchors (exclude T). Gammas applied in
reconstruction are always the *donor* coefficients from that fold.

Self-donor rows are a sanity check (near-perfect after scaling).

This bounds cross-anchor transferability among the three available African
references. It does not establish accuracy for the other 51 countries.

Run from repo root:
  python api/preprocess/figures/heldout_anchor_hourly_eval.py
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

API_ROOT = Path(__file__).resolve().parents[2]
PREPROCESS_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(API_ROOT))

from preprocess.pipeline.assign_anchors import (  # noqa: E402
    FULL_COLS,
    _feature_distances,
    load_matching_features,
)
from preprocess.pipeline.country_centroids import ANCHOR_COUNTRIES, ANCHOR_REFERENCE_YEARS  # noqa: E402
from preprocess.pipeline.generate_hourly_from_anchors import (  # noqa: E402
    _baseline_shares_for_year,
    _load_anchor_hourly,
    _shape_lookup_table,
)
from preprocess.pipeline.hourly_profile_adjust import (  # noqa: E402
    DEFAULT_GAMMA_CDD,
    DEFAULT_GAMMA_HDD,
    adjust_hourly_shares,
    estimate_weather_gammas_from_anchor,
    load_era5_temperature,
)
from preprocess.pipeline.normalize_anchor_timeseries import DEMAND_COL  # noqa: E402

OUT_DIR = PREPROCESS_ROOT / "charts" / "validation"
DETAIL_CSV = OUT_DIR / "hourly_v1_heldout_anchor_transfer.csv"
SUMMARY_CSV = OUT_DIR / "hourly_v1_heldout_anchor_transfer_summary.csv"
SUMMARY_JSON = OUT_DIR / "hourly_v1_heldout_anchor_transfer_summary.json"

# Floors applied to OLS donors remaining in the fold (all three anchors).
OLS_FLOOR_CDD = 0.020
OLS_FLOOR_HDD = 0.012


def _calibrate_gammas_excluding(
    anchor_hourly: dict[str, pd.DataFrame],
    exclude: str | None,
) -> dict[str, tuple[float, float, str]]:
    """Donor weather coefficients with held-out target excluded from estimation.

    Returns mapping donor -> (gamma_cdd, gamma_hdd, source_tag).
    """
    out: dict[str, tuple[float, float, str]] = {}
    for anchor in ANCHOR_COUNTRIES:
        if exclude is not None and anchor == exclude:
            continue
        ref_year = ANCHOR_REFERENCE_YEARS[anchor]
        try:
            dem = anchor_hourly[anchor]
            dem = dem[dem["datetime"].dt.year == ref_year].copy()
            wx = load_era5_temperature(anchor, ref_year)
            merged = dem.merge(wx, on="datetime", how="inner")
            g_cdd, g_hdd = estimate_weather_gammas_from_anchor(
                merged[DEMAND_COL], merged["temp_c"]
            )
            out[anchor] = (
                max(g_cdd, OLS_FLOOR_CDD),
                max(g_hdd, OLS_FLOOR_HDD),
                f"ols_on_{anchor.replace(' ', '_').lower()}_excl_{str(exclude).replace(' ', '_').lower() if exclude else 'none'}",
            )
        except Exception:  # noqa: BLE001
            out[anchor] = (DEFAULT_GAMMA_CDD, DEFAULT_GAMMA_HDD, "module_defaults")
    return out


def _load_factor(demand: np.ndarray) -> float:
    peak = float(np.max(demand))
    if peak <= 0:
        return float("nan")
    return float(np.mean(demand) / peak)


def _diurnal(demand: np.ndarray, hours: pd.DatetimeIndex) -> np.ndarray:
    df = pd.DataFrame({"h": hours.hour, "d": demand})
    profile = df.groupby("h")["d"].mean().reindex(range(24))
    m = float(profile.mean())
    if m > 0:
        profile = profile / m
    return profile.to_numpy(dtype=float)


def _monthly_shares(demand: np.ndarray, hours: pd.DatetimeIndex) -> np.ndarray:
    df = pd.DataFrame({"m": hours.month, "d": demand})
    monthly = df.groupby("m")["d"].sum().reindex(range(1, 13)).fillna(0.0)
    total = float(monthly.sum())
    if total > 0:
        monthly = monthly / total
    return monthly.to_numpy(dtype=float)


def _corr(a: np.ndarray, b: np.ndarray) -> float:
    mask = np.isfinite(a) & np.isfinite(b)
    if int(mask.sum()) < 3:
        return float("nan")
    if float(np.std(a[mask])) == 0.0 or float(np.std(b[mask])) == 0.0:
        return float("nan")
    return float(np.corrcoef(a[mask], b[mask])[0, 1])


def _series_metrics(truth: np.ndarray, recon: np.ndarray, hours: pd.DatetimeIndex) -> dict[str, float]:
    return {
        "hourly_pearson_r": _corr(truth, recon),
        "peak_mape_pct": float(abs(np.max(recon) - np.max(truth)) / max(np.max(truth), 1e-12) * 100.0),
        "load_factor_truth": _load_factor(truth),
        "load_factor_recon": _load_factor(recon),
        "load_factor_abs_diff": abs(_load_factor(recon) - _load_factor(truth)),
        "diurnal_pearson_r": _corr(_diurnal(truth, hours), _diurnal(recon, hours)),
        "monthly_pearson_r": _corr(_monthly_shares(truth, hours), _monthly_shares(recon, hours)),
    }


def _align_truth(
    truth_df: pd.DataFrame,
    year: int,
    timestamps: pd.DatetimeIndex,
) -> np.ndarray:
    year_df = truth_df[truth_df["datetime"].dt.year == int(year)].copy()
    year_df = year_df.sort_values("datetime")
    mapped = pd.Series(
        year_df[DEMAND_COL].to_numpy(dtype=float),
        index=pd.DatetimeIndex(year_df["datetime"]),
    )
    aligned = timestamps.map(mapped).to_numpy(dtype=float)
    if np.isnan(aligned).any():
        fill = float(np.nanmean(aligned))
        aligned = np.where(np.isnan(aligned), fill if np.isfinite(fill) else 0.0, aligned)
    return aligned


def main() -> int:
    OUT_DIR.mkdir(parents=True, exist_ok=True)

    features = load_matching_features()
    feat_idx = features.set_index("country")
    dist = _feature_distances(features, FULL_COLS, continuous_climate=True).set_index("country")

    anchor_hourly = _load_anchor_hourly()
    shape_tables = {
        a: _shape_lookup_table(anchor_hourly[a], ANCHOR_REFERENCE_YEARS[a]) for a in ANCHOR_COUNTRIES
    }

    rows: list[dict] = []
    for truth_country in ANCHOR_COUNTRIES:
        year = int(ANCHOR_REFERENCE_YEARS[truth_country])
        # Fold-wise weather coefficients: never estimate from the held-out target.
        gammas = _calibrate_gammas_excluding(anchor_hourly, exclude=truth_country)

        timestamps, _ = _baseline_shares_for_year(year, shape_tables[truth_country])
        truth = _align_truth(anchor_hourly[truth_country], year, timestamps)
        annual_mwh = float(truth.sum())
        if annual_mwh <= 0:
            raise ValueError(f"Non-positive truth annual total for {truth_country} {year}")

        truth_feat = feat_idx.loc[truth_country]
        access = float(truth_feat["access_electricity_pct"])
        demand_pc = float(truth_feat["demand_pc_kwh"])
        gdp = (
            float(truth_feat["gdp_pc_ppp_const"])
            if pd.notna(truth_feat.get("gdp_pc_ppp_const"))
            else None
        )

        for donor in ANCHOR_COUNTRIES:
            feat_dist = float(dist.loc[truth_country, f"feat_dist_{donor}"])
            if truth_country == donor:
                feat_dist = 0.0
                # Self fold: calibrate including the self donor (identity check only).
                self_gammas = _calibrate_gammas_excluding(anchor_hourly, exclude=None)
                gamma_cdd, gamma_hdd, gamma_src = self_gammas[donor]
            else:
                gamma_cdd, gamma_hdd, gamma_src = gammas[donor]

            donor_feat = feat_idx.loc[donor]
            anchor_access = float(donor_feat["access_electricity_pct"])
            anchor_demand_pc = float(donor_feat["demand_pc_kwh"])
            _, baseline = _baseline_shares_for_year(year, shape_tables[donor])

            recon_raw = baseline * annual_mwh
            m_raw = _series_metrics(truth, recon_raw, timestamps)
            rows.append(
                {
                    "truth_country": truth_country,
                    "reference_year": year,
                    "donor_anchor": donor,
                    "transfer_type": "self" if donor == truth_country else "held_out",
                    "adaptation": "none",
                    "feature_distance": feat_dist,
                    "reshape_intensity": 0.0,
                    "gamma_cdd": gamma_cdd,
                    "gamma_hdd": gamma_hdd,
                    "gamma_source": gamma_src,
                    **m_raw,
                }
            )

            shares, diagnostics = adjust_hourly_shares(
                baseline,
                timestamps,
                country=truth_country,
                anchor=donor,
                feature_distance=feat_dist,
                access_pct=access,
                demand_pc_kwh=demand_pc,
                gdp_pc_ppp=gdp,
                anchor_access_pct=anchor_access,
                anchor_demand_pc_kwh=anchor_demand_pc,
                gamma_cdd=gamma_cdd,
                gamma_hdd=gamma_hdd,
                year=year,
            )
            recon_adapt = shares * annual_mwh
            m_adapt = _series_metrics(truth, recon_adapt, timestamps)
            rows.append(
                {
                    "truth_country": truth_country,
                    "reference_year": year,
                    "donor_anchor": donor,
                    "transfer_type": "self" if donor == truth_country else "held_out",
                    "adaptation": "full",
                    "feature_distance": feat_dist,
                    "reshape_intensity": float(diagnostics["reshape_intensity"]),
                    "gamma_cdd": gamma_cdd,
                    "gamma_hdd": gamma_hdd,
                    "gamma_source": gamma_src,
                    **m_adapt,
                }
            )

    detail = pd.DataFrame(rows)
    detail.to_csv(DETAIL_CSV, index=False)

    held = detail[(detail["transfer_type"] == "held_out") & (detail["adaptation"] == "full")].copy()
    held_none = detail[(detail["transfer_type"] == "held_out") & (detail["adaptation"] == "none")]
    self_full = detail[(detail["transfer_type"] == "self") & (detail["adaptation"] == "full")]

    def _summ(scope: str, df: pd.DataFrame) -> dict:
        return {
            "scope": scope,
            "n_pairs": int(len(df)),
            "median_hourly_r": float(df["hourly_pearson_r"].median()),
            "median_diurnal_r": float(df["diurnal_pearson_r"].median()),
            "median_monthly_r": float(df["monthly_pearson_r"].median()),
            "median_peak_mape_pct": float(df["peak_mape_pct"].median()),
            "median_load_factor_abs_diff": float(df["load_factor_abs_diff"].median()),
            "min_hourly_r": float(df["hourly_pearson_r"].min()),
            "max_hourly_r": float(df["hourly_pearson_r"].max()),
        }

    summary = pd.DataFrame(
        [
            _summ("held_out_full_adapt", held),
            _summ("self_full_adapt", self_full),
            _summ("held_out_no_adapt", held_none),
        ]
    )
    summary.to_csv(SUMMARY_CSV, index=False)
    SUMMARY_JSON.write_text(
        json.dumps(
            {
                "summary": summary.to_dict(orient="records"),
                "held_out_full_adapt_pairs": held[
                    [
                        "truth_country",
                        "donor_anchor",
                        "feature_distance",
                        "reshape_intensity",
                        "gamma_cdd",
                        "gamma_hdd",
                        "gamma_source",
                        "hourly_pearson_r",
                        "diurnal_pearson_r",
                        "monthly_pearson_r",
                        "peak_mape_pct",
                        "load_factor_abs_diff",
                    ]
                ].to_dict(orient="records"),
                "protocol": {
                    "weather_gammas": "donor-side; fold excludes held-out target from coefficient estimation",
                    "nigeria_anchor": "Mendeley National Unsuppressed Demand (2016)",
                },
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    print(summary.to_string(index=False))
    print("\nHeld-out full-adapt pairs (independent gamma fold):")
    cols = [
        "truth_country",
        "donor_anchor",
        "gamma_cdd",
        "gamma_hdd",
        "gamma_source",
        "hourly_pearson_r",
        "diurnal_pearson_r",
        "monthly_pearson_r",
        "peak_mape_pct",
        "load_factor_abs_diff",
    ]
    print(held[cols].sort_values(["truth_country", "donor_anchor"]).to_string(index=False))
    print(f"\nWrote {DETAIL_CSV}")
    print(f"Wrote {SUMMARY_CSV}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
