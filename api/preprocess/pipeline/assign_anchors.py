"""Multi-criteria anchor assignment for hourly shape transfer (REPSA V1).

Default method (`full`) matches each country to South Africa, Nigeria, or
Algeria using access, demand per capita, income, urbanization, electricity
sector shares, and continuously climate-weighted CDD/HDD. Geography is not
used in the default score (`GEO_WEIGHT_FULL = 0`): proximity is a weak proxy
for load shape under uneven access. Nigeria's 2016 anchor is the Mendeley
unsuppressed (outage-adjusted) national reconstruction; all countries may be
assigned to it under feature-distance matching.

Sensitivity methods: `haversine` (legacy geography-only) and `climate`
(CDD/HDD only, naive).

Run from repo root:
  python api/preprocess/pipeline/assign_anchors.py
  python api/preprocess/pipeline/assign_anchors.py --method haversine
"""

from __future__ import annotations

import argparse
import math
import sys
from pathlib import Path

import numpy as np
import pandas as pd

PREPROCESS_ROOT = Path(__file__).resolve().parents[1]
API_ROOT = PREPROCESS_ROOT.parent
sys.path.insert(0, str(API_ROOT))

from preprocess.pipeline.country_centroids import (  # noqa: E402
    ANCHOR_COUNTRIES,
    ANCHOR_REFERENCE_YEARS,
    COUNTRY_CENTROIDS,
)

FEATURES_CSV = PREPROCESS_ROOT / "data" / "normalized" / "matching_features.csv"
ASSIGNMENTS_OUT = PREPROCESS_ROOT / "charts" / "validation" / "anchor_country_assignments.csv"
SENSITIVITY_OUT = PREPROCESS_ROOT / "charts" / "validation" / "anchor_assignment_sensitivity.csv"

# Default full assignment is feature-only. Keep the hook at 0 so sensitivity
# experiments can still pass a non-zero geo_weight without changing V1.
GEO_WEIGHT_FULL = 0.0
GEO_SCALE_KM = 4000.0

CLIMATE_COLS = ("cdd_annual_sum", "hdd_annual_sum")
SOCIO_COLS = (
    "access_electricity_pct",
    "demand_pc_kwh",
    "gdp_pc_ppp_const",
    "urban_population_pct",
)
SECTOR_COLS = ("elec_industry_share", "elec_households_share")
LOG1P_COLS = frozenset({"cdd_annual_sum", "hdd_annual_sum", "demand_pc_kwh", "gdp_pc_ppp_const"})
FULL_COLS = CLIMATE_COLS + SOCIO_COLS + SECTOR_COLS


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    radius_km = 6371.0
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2) ** 2
    return 2 * radius_km * math.asin(min(1.0, math.sqrt(a)))


def load_matching_features(path: Path | None = None) -> pd.DataFrame:
    df = pd.read_csv(path or FEATURES_CSV, dtype={"iso2": str}, keep_default_na=False, na_values=[""])
    for col in FULL_COLS:
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce")
    return df


def _geo_distance_to_anchor(country: str, anchor: str) -> float:
    if country not in COUNTRY_CENTROIDS or anchor not in COUNTRY_CENTROIDS:
        return np.nan
    lat, lon = COUNTRY_CENTROIDS[country]
    alat, alon = COUNTRY_CENTROIDS[anchor]
    return haversine_km(lat, lon, alat, alon)


def _standardize(frame: pd.DataFrame, cols: tuple[str, ...]) -> pd.DataFrame:
    work = pd.DataFrame(index=frame.index)
    for col in cols:
        series = pd.to_numeric(frame[col], errors="coerce")
        if col in LOG1P_COLS:
            series = np.log1p(series.clip(lower=0))
        work[col] = series
    med = work.median(numeric_only=True)
    iqr = (work.quantile(0.75) - work.quantile(0.25)).replace(0, np.nan)
    iqr = iqr.fillna(1.0)
    filled = work.fillna(med)
    return (filled - med) / iqr


def _feature_distances(
    features: pd.DataFrame,
    cols: tuple[str, ...],
    continuous_climate: bool = False,
) -> pd.DataFrame:
    """Feature-space distances to each anchor.

    When ``continuous_climate`` is True, climate columns contribute with weight
    ``climate_weight`` in [0, 1] derived from access / demand / GDP, while
    socioeconomic and sector columns retain full weight.
    """
    from preprocess.pipeline.hourly_profile_adjust import climate_weight

    z = _standardize(features, cols)
    z.index = features["country"].to_numpy()
    missing = [a for a in ANCHOR_COUNTRIES if a not in z.index]
    if missing:
        raise KeyError(f"Anchors missing from matching features: {missing}")
    feat_lookup = features.set_index("country")
    socio_sector = [c for c in (SOCIO_COLS + SECTOR_COLS) if c in z.columns]
    climate_cols = [c for c in CLIMATE_COLS if c in z.columns]
    rows = []
    for country, vector in z.iterrows():
        rec = {"country": country}
        w_clim = 1.0
        if continuous_climate and country in feat_lookup.index:
            row = feat_lookup.loc[country]
            w_clim = climate_weight(
                float(row["access_electricity_pct"]) if pd.notna(row.get("access_electricity_pct")) else None,
                float(row["demand_pc_kwh"]) if pd.notna(row.get("demand_pc_kwh")) else None,
                float(row["gdp_pc_ppp_const"]) if pd.notna(row.get("gdp_pc_ppp_const")) else None,
            )
        rec["climate_weight"] = float(w_clim)
        rec["climate_in_matching"] = bool(w_clim > 0.05)  # diagnostic only

        for anchor in ANCHOR_COUNTRIES:
            if continuous_climate:
                parts = []
                if socio_sector:
                    delta_s = vector.loc[socio_sector].to_numpy(dtype=float) - z.loc[anchor, socio_sector].to_numpy(
                        dtype=float
                    )
                    parts.extend(list(delta_s**2))
                if climate_cols and w_clim > 0:
                    delta_c = vector.loc[climate_cols].to_numpy(dtype=float) - z.loc[anchor, climate_cols].to_numpy(
                        dtype=float
                    )
                    parts.extend(list(w_clim * (delta_c**2)))
                rec[f"feat_dist_{anchor}"] = float(np.sqrt(np.mean(parts))) if parts else float("nan")
            else:
                active = list(z.columns)
                delta = vector.loc[active].to_numpy(dtype=float) - z.loc[anchor, active].to_numpy(dtype=float)
                rec[f"feat_dist_{anchor}"] = float(np.sqrt(np.nanmean(delta**2)))
        rows.append(rec)
    return pd.DataFrame(rows)


def assign_anchors(
    features: pd.DataFrame | None = None,
    method: str = "full",
    geo_weight: float = GEO_WEIGHT_FULL,
) -> pd.DataFrame:
    """Return one assignment row per country."""
    if method not in {"haversine", "climate", "full"}:
        raise ValueError(f"Unknown method: {method}")
    features = load_matching_features() if features is None else features.copy()

    if method == "climate":
        dist = _feature_distances(features, CLIMATE_COLS, continuous_climate=False)
        geo_weight = 0.0
    elif method == "full":
        dist = _feature_distances(features, FULL_COLS, continuous_climate=True)
    else:
        dist = pd.DataFrame(
            {
                "country": features["country"],
                "climate_in_matching": False,
                "climate_weight": 0.0,
            }
        )
        geo_weight = 1.0

    rows = []
    for _, drow in dist.iterrows():
        country = str(drow["country"])
        scores = {}
        for anchor in ANCHOR_COUNTRIES:
            geo = _geo_distance_to_anchor(country, anchor)
            geo_unit = 0.0 if pd.isna(geo) else min(float(geo) / GEO_SCALE_KM, 2.0)
            feat = float(drow[f"feat_dist_{anchor}"]) if method != "haversine" else geo_unit
            if method == "haversine":
                score = geo_unit if not pd.isna(geo) else np.inf
            else:
                score = math.sqrt((1.0 - geo_weight) * feat**2 + geo_weight * geo_unit**2)
            scores[anchor] = {
                "score": score,
                "geo_km": geo,
                "feat_dist": None if method == "haversine" else feat,
            }

        if country in ANCHOR_COUNTRIES:
            chosen = country
            reason = "self_anchor"
        else:
            chosen = min(ANCHOR_COUNTRIES, key=lambda a: scores[a]["score"])
            reason = "feature_nearest"

        feat_to_chosen = scores[chosen]["feat_dist"]
        rec = {
            "country": country,
            "assigned_anchor": chosen,
            "anchor_reference_year": ANCHOR_REFERENCE_YEARS[chosen],
            "assignment_method": method,
            "assignment_reason": reason,
            "climate_weight": float(drow["climate_weight"])
            if "climate_weight" in drow.index and pd.notna(drow["climate_weight"])
            else (1.0 if method == "climate" else 0.0),
            "climate_in_matching": bool(drow["climate_in_matching"])
            if "climate_in_matching" in drow.index and method == "full"
            else method == "climate",
            "feat_dist_to_assigned": feat_to_chosen,
        }
        for anchor in ANCHOR_COUNTRIES:
            key = anchor.lower().replace(" ", "_")
            rec[f"score_{key}"] = scores[anchor]["score"]
            rec[f"geo_km_{key}"] = scores[anchor]["geo_km"]
            rec[f"feat_dist_{key}"] = scores[anchor]["feat_dist"]
        rows.append(rec)

    out = pd.DataFrame(rows).sort_values("country").reset_index(drop=True)
    return out


def assignment_sensitivity(features: pd.DataFrame | None = None) -> pd.DataFrame:
    features = load_matching_features() if features is None else features
    pieces = []
    for method in ("haversine", "climate", "full"):
        assigned = assign_anchors(features, method=method)
        pieces.append(
            assigned.rename(columns={"assigned_anchor": method})[["country", method]]
        )
    merged = pieces[0]
    for piece in pieces[1:]:
        merged = merged.merge(piece, on="country")
    merged["haversine_vs_full"] = merged["haversine"] != merged["full"]
    merged["climate_vs_full"] = merged["climate"] != merged["full"]
    return merged.sort_values("country").reset_index(drop=True)


def write_assignments(
    method: str = "full",
    assignments_out: Path | None = None,
    sensitivity_out: Path | None = None,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    features = load_matching_features()
    assigned = assign_anchors(features, method=method)
    sensitivity = assignment_sensitivity(features)
    assignments_path = assignments_out or ASSIGNMENTS_OUT
    sensitivity_path = sensitivity_out or SENSITIVITY_OUT
    assignments_path.parent.mkdir(parents=True, exist_ok=True)
    assigned.to_csv(assignments_path, index=False)
    sensitivity.to_csv(sensitivity_path, index=False)
    return assigned, sensitivity


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Assign countries to hourly demand anchors.")
    parser.add_argument("--method", choices=("haversine", "climate", "full"), default="full")
    parser.add_argument("--assignments-out", type=Path, default=ASSIGNMENTS_OUT)
    parser.add_argument("--sensitivity-out", type=Path, default=SENSITIVITY_OUT)
    return parser.parse_args()


def main() -> int:
    args = _parse_args()
    assigned, sensitivity = write_assignments(
        method=args.method,
        assignments_out=args.assignments_out,
        sensitivity_out=args.sensitivity_out,
    )
    counts = assigned["assigned_anchor"].value_counts().to_dict()
    switched = int(sensitivity["haversine_vs_full"].sum())
    print(f"Method: {args.method}")
    print(f"Assignments: {counts}")
    print(f"Countries differing haversine vs full: {switched}")
    print(f"Wrote {args.assignments_out}")
    print(f"Wrote {args.sensitivity_out}")
    if "climate_weight" in assigned.columns:
        print(
            "Climate weight: "
            f"min={assigned['climate_weight'].min():.3f}, "
            f"median={assigned['climate_weight'].median():.3f}, "
            f"max={assigned['climate_weight'].max():.3f}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
