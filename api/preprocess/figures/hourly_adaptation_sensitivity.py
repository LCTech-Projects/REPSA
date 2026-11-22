"""Weather-coefficient sensitivity, component ablation, and assignment-table export.

Writes:
  charts/validation/hourly_v1_weather_gamma_sensitivity_2023.csv
  charts/validation/hourly_v1_weather_gamma_sensitivity_summary.csv
  charts/validation/hourly_v1_component_ablation_2023.csv
  charts/validation/hourly_v1_component_ablation_summary.csv
  charts/validation/anchor_country_assignments_table.csv

Run from repo root:
  python api/preprocess/figures/hourly_adaptation_sensitivity.py
"""

from __future__ import annotations

import sys
from itertools import combinations
from pathlib import Path

import numpy as np
import pandas as pd

PREPROCESS_ROOT = Path(__file__).resolve().parents[1]
API_ROOT = PREPROCESS_ROOT.parent
sys.path.insert(0, str(API_ROOT))

from preprocess.pipeline.assign_anchors import assign_anchors  # noqa: E402
from preprocess.pipeline.country_centroids import ANCHOR_COUNTRIES, ANCHOR_REFERENCE_YEARS  # noqa: E402
from preprocess.pipeline.generate_hourly_from_anchors import (  # noqa: E402
    _baseline_shares_for_year,
    _calibrate_gammas,
    _load_anchor_hourly,
    _shape_lookup_table,
)
from preprocess.pipeline.hourly_profile_adjust import adjust_hourly_shares  # noqa: E402

OUT_DIR = PREPROCESS_ROOT / "charts" / "validation"
FEATURES_CSV = PREPROCESS_ROOT / "data" / "normalized" / "matching_features.csv"
YEAR = 2023

# Multipliers on the deployed floored gammas used in generation.
GAMMA_SCENARIOS = {
    "low_0.5x": 0.5,
    "default_1.0x": 1.0,
    "high_1.5x": 1.5,
    "high_2.0x": 2.0,
}


def _pairwise_same_anchor_corr(shares: dict[str, np.ndarray], assign: pd.DataFrame) -> float:
    corrs: list[float] = []
    for _, g in assign.reset_index().groupby("assigned_anchor"):
        countries = [c for c in g["country"].tolist() if c in shares]
        for a, b in combinations(countries, 2):
            corrs.append(float(np.corrcoef(shares[a], shares[b])[0, 1]))
    return float(np.median(corrs)) if corrs else float("nan")


def main() -> int:
    assign = assign_anchors(method="full")
    feat = pd.read_csv(FEATURES_CSV).set_index("country")
    anchor_hourly = _load_anchor_hourly()
    shapes = {
        a: _shape_lookup_table(anchor_hourly[a], ANCHOR_REFERENCE_YEARS[a]) for a in ANCHOR_COUNTRIES
    }
    base_gammas = _calibrate_gammas(anchor_hourly)

    # Compact assignment table (all 54 countries).
    assignment_table = assign[
        [
            "country",
            "assigned_anchor",
            "anchor_reference_year",
            "feat_dist_to_assigned",
            "climate_weight",
            "assignment_reason",
        ]
    ].copy()
    assignment_table = assignment_table.sort_values(["assigned_anchor", "country"])
    assignment_table_path = OUT_DIR / "anchor_country_assignments_table.csv"
    assignment_table.to_csv(assignment_table_path, index=False)

    non_anchors = [c for c in assign["country"] if c not in ANCHOR_COUNTRIES]
    rows = []
    summaries = []
    for label, mult in GAMMA_SCENARIOS.items():
        shares: dict[str, np.ndarray] = {}
        corrs_vs_base: list[float] = []
        for country in non_anchors:
            row_a = assign.set_index("country").loc[country]
            anchor = str(row_a["assigned_anchor"])
            feat_dist = float(row_a["feat_dist_to_assigned"])
            f = feat.loc[country]
            af = feat.loc[anchor]
            access = float(f["access_electricity_pct"])
            demand_pc = float(f["demand_pc_kwh"])
            gdp = (
                float(f["gdp_pc_ppp_const"])
                if pd.notna(f.get("gdp_pc_ppp_const"))
                else None
            )
            g_cdd, g_hdd = base_gammas[anchor]
            g_cdd *= mult
            g_hdd *= mult
            ts, baseline = _baseline_shares_for_year(YEAR, shapes[anchor])
            adapted, diag = adjust_hourly_shares(
                baseline,
                ts,
                country=country,
                anchor=anchor,
                feature_distance=feat_dist,
                access_pct=access,
                demand_pc_kwh=demand_pc,
                gdp_pc_ppp=gdp,
                anchor_access_pct=float(af["access_electricity_pct"]),
                anchor_demand_pc_kwh=float(af["demand_pc_kwh"]),
                gamma_cdd=g_cdd,
                gamma_hdd=g_hdd,
                year=YEAR,
            )
            shares[country] = adapted
            corrs_vs_base.append(float(np.corrcoef(adapted, baseline)[0, 1]))
            rows.append(
                {
                    "scenario": label,
                    "gamma_multiplier": mult,
                    "country": country,
                    "assigned_anchor": anchor,
                    "corr_vs_unadapted": corrs_vs_base[-1],
                    "mod_std": diag["mod_std"],
                    "gamma_cdd": g_cdd,
                    "gamma_hdd": g_hdd,
                }
            )
        summaries.append(
            {
                "scenario": label,
                "gamma_multiplier": mult,
                "n_non_anchor_countries": len(non_anchors),
                "same_anchor_median_pairwise_corr": _pairwise_same_anchor_corr(
                    shares, assign
                ),
                "median_corr_vs_unadapted": float(np.median(corrs_vs_base)),
            }
        )

    detail = pd.DataFrame(rows)
    summary = pd.DataFrame(summaries)
    detail_path = OUT_DIR / "hourly_v1_weather_gamma_sensitivity_2023.csv"
    summary_path = OUT_DIR / "hourly_v1_weather_gamma_sensitivity_summary.csv"
    detail.to_csv(detail_path, index=False)
    summary.to_csv(summary_path, index=False)

    # Component ablation (none / calendar-only / weather-only / full).
    ablation_rows = []
    ablation_shares: dict[str, dict[str, np.ndarray]] = {
        "none": {},
        "cal": {},
        "wx": {},
        "full": {},
    }
    for country in non_anchors:
        row_a = assign.set_index("country").loc[country]
        anchor = str(row_a["assigned_anchor"])
        feat_dist = float(row_a["feat_dist_to_assigned"])
        f = feat.loc[country]
        af = feat.loc[anchor]
        access = float(f["access_electricity_pct"])
        demand_pc = float(f["demand_pc_kwh"])
        gdp = float(f["gdp_pc_ppp_const"]) if pd.notna(f.get("gdp_pc_ppp_const")) else None
        g_cdd, g_hdd = base_gammas[anchor]
        ts, baseline = _baseline_shares_for_year(YEAR, shapes[anchor])
        kwargs = dict(
            country=country,
            anchor=anchor,
            feature_distance=feat_dist,
            access_pct=access,
            demand_pc_kwh=demand_pc,
            gdp_pc_ppp=gdp,
            anchor_access_pct=float(af["access_electricity_pct"]),
            anchor_demand_pc_kwh=float(af["demand_pc_kwh"]),
            year=YEAR,
        )
        full, _ = adjust_hourly_shares(baseline, ts, gamma_cdd=g_cdd, gamma_hdd=g_hdd, **kwargs)
        cal, _ = adjust_hourly_shares(baseline, ts, gamma_cdd=0.0, gamma_hdd=0.0, **kwargs)
        # Weather-only: zero structural gap by matching socio to the anchor.
        wx, _ = adjust_hourly_shares(
            baseline,
            ts,
            gamma_cdd=g_cdd,
            gamma_hdd=g_hdd,
            country=country,
            anchor=anchor,
            feature_distance=feat_dist,
            access_pct=float(af["access_electricity_pct"]),
            demand_pc_kwh=float(af["demand_pc_kwh"]),
            gdp_pc_ppp=gdp,
            anchor_access_pct=float(af["access_electricity_pct"]),
            anchor_demand_pc_kwh=float(af["demand_pc_kwh"]),
            year=YEAR,
        )
        ablation_shares["none"][country] = baseline
        ablation_shares["cal"][country] = cal
        ablation_shares["wx"][country] = wx
        ablation_shares["full"][country] = full
        ablation_rows.append(
            {
                "country": country,
                "assigned_anchor": anchor,
                "corr_full_vs_none": float(np.corrcoef(full, baseline)[0, 1]),
                "corr_cal_vs_none": float(np.corrcoef(cal, baseline)[0, 1]),
                "corr_wx_vs_none": float(np.corrcoef(wx, baseline)[0, 1]),
                "corr_full_vs_cal": float(np.corrcoef(full, cal)[0, 1]),
                "corr_full_vs_wx": float(np.corrcoef(full, wx)[0, 1]),
                "feat_dist": feat_dist,
                "reshape_intensity": float(1.0 - np.exp(-feat_dist)),
                "climate_weight": float(row_a["climate_weight"]),
            }
        )
    ab_detail = pd.DataFrame(ablation_rows)
    ab_detail_path = OUT_DIR / "hourly_v1_component_ablation_2023.csv"
    ab_detail.to_csv(ab_detail_path, index=False)
    n_pairs = int(
        sum(
            len(list(combinations([c for c in g["country"] if c in ablation_shares["full"]], 2)))
            for _, g in assign.reset_index().groupby("assigned_anchor")
        )
    )
    ab_summary_rows = []
    for cfg, label in (("none", "none"), ("cal", "cal"), ("wx", "wx"), ("full", "full")):
        shares = ablation_shares[cfg]
        vs_none = [
            float(np.corrcoef(shares[c], ablation_shares["none"][c])[0, 1]) for c in shares
        ]
        ab_summary_rows.append(
            {
                "configuration": label,
                "same_anchor_median_pairwise_corr": _pairwise_same_anchor_corr(shares, assign),
                "median_corr_vs_unadapted": float(np.median(vs_none)),
                "n_pairwise_comparisons": n_pairs,
                "n_non_anchor": len(non_anchors),
            }
        )
    ab_summary = pd.DataFrame(ab_summary_rows)
    ab_summary_path = OUT_DIR / "hourly_v1_component_ablation_summary.csv"
    ab_summary.to_csv(ab_summary_path, index=False)

    print(f"Wrote {assignment_table_path}")
    print(f"Wrote {detail_path}")
    print(f"Wrote {summary_path}")
    print(f"Wrote {ab_detail_path}")
    print(f"Wrote {ab_summary_path}")
    print(summary.to_string(index=False))
    print(ab_summary.to_string(index=False))
    print(
        "Assignment counts:",
        assignment_table["assigned_anchor"].value_counts().to_dict(),
        "n=",
        len(assignment_table),
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
