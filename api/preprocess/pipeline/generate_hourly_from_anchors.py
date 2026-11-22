"""Generate hourly electricity demand CSVs — REPSA V1 assign–adapt reconstruction.

1. Anchor assignment: multi-criteria nearest-anchor match with continuous
   climate weight.
2. Profile adaptation: country-adaptive reshape of the assigned anchor shares
   (calendar, socioeconomic contrast, ERA5 weather response scaled by climate
   weight, intensity from feature-space distance), then renormalize and scale
   to annual demand so sum_t E_{c,y,t} = E_{c,y}^{ann}.

Run from repo root:
  python api/preprocess/pipeline/generate_hourly_from_anchors.py
  python api/preprocess/pipeline/generate_hourly_from_anchors.py --dry-run
  python api/preprocess/pipeline/generate_hourly_from_anchors.py --only Kenya
  python api/preprocess/pipeline/generate_hourly_from_anchors.py --no-adapt  # assignment + scale only
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

import numpy as np
import pandas as pd

PREPROCESS_ROOT = Path(__file__).resolve().parents[1]
API_ROOT = PREPROCESS_ROOT.parent
sys.path.insert(0, str(API_ROOT))

from preprocess.pipeline.assign_anchors import assign_anchors, write_assignments  # noqa: E402
from preprocess.pipeline.country_centroids import ANCHOR_COUNTRIES, ANCHOR_REFERENCE_YEARS  # noqa: E402
from preprocess.pipeline.hourly_profile_adjust import (  # noqa: E402
    adjust_hourly_shares,
    estimate_weather_gammas_from_anchor,
    load_era5_temperature,
)
from preprocess.pipeline.normalize_anchor_timeseries import (  # noqa: E402
    DEMAND_COL,
    load_algeria_timeseries,
    load_nigeria_timeseries,
    load_south_africa_timeseries,
    normalize_all,
)

YEARLY_CSV = API_ROOT / "data" / "historical" / "yearly_historical_data.csv"
HOURLY_DIR = API_ROOT / "data" / "historical" / "hourly"
FEATURES_CSV = PREPROCESS_ROOT / "data" / "normalized" / "matching_features.csv"
PER_CAPITA_COL = "electricity_demand_per_capita (kWh/person)"
PER_CAPITA_WITH_ACCESS_COL = "electricity_demand_per_capita_with_access (kWh/person)"
METHOD_TAG = "repsa_v1_assign_adapt"


def _country_csv_name(country: str) -> str:
    return country.replace(" ", "_") + ".csv"


def _load_anchor_hourly() -> dict[str, pd.DataFrame]:
    loaders = {
        "South Africa": load_south_africa_timeseries,
        "Nigeria": load_nigeria_timeseries,
        "Algeria": load_algeria_timeseries,
    }
    return {name: loader() for name, loader in loaders.items()}


def _shape_lookup_table(anchor_df: pd.DataFrame, reference_year: int) -> pd.Series:
    year_df = anchor_df[anchor_df["datetime"].dt.year == reference_year].copy()
    if year_df.empty:
        raise ValueError(f"No anchor rows for reference year {reference_year}")

    year_df["month"] = year_df["datetime"].dt.month
    year_df["day"] = year_df["datetime"].dt.day
    year_df["hour"] = year_df["datetime"].dt.hour
    grouped = year_df.groupby(["month", "day", "hour"], as_index=True)[DEMAND_COL].sum()
    grouped = grouped.clip(lower=0)
    total = grouped.sum()
    if total <= 0:
        raise ValueError(f"Non-positive anchor demand total for year {reference_year}")
    weights = grouped / total

    month_hour = year_df.groupby(["month", "hour"])[DEMAND_COL].sum()
    month_hour = (month_hour / month_hour.sum()).rename("mh_weight")
    global_hour = year_df.groupby("hour")[DEMAND_COL].sum()
    global_hour = (global_hour / global_hour.sum()).rename("h_weight")

    weights.attrs["month_hour"] = month_hour
    weights.attrs["global_hour"] = global_hour
    return weights


def _lookup_weight(weights: pd.Series, month: int, day: int, hour: int) -> float:
    key = (month, day, hour)
    if key in weights.index:
        return float(weights.loc[key])

    if month == 2 and day == 29:
        fallback = (2, 28, hour)
        if fallback in weights.index:
            return float(weights.loc[fallback])

    month_hour = weights.attrs["month_hour"]
    mh_key = (month, hour)
    if mh_key in month_hour.index:
        return float(month_hour.loc[mh_key])

    global_hour = weights.attrs["global_hour"]
    return float(global_hour.loc[hour])


def _baseline_shares_for_year(year: int, weights: pd.Series) -> tuple[pd.DatetimeIndex, np.ndarray]:
    hours = pd.date_range(f"{year}-01-01 00:00:00", f"{year}-12-31 23:00:00", freq="h")
    raw = np.array(
        [_lookup_weight(weights, ts.month, ts.day, ts.hour) for ts in hours],
        dtype=float,
    )
    total = raw.sum()
    if total <= 0:
        raise ValueError(f"Zero weight sum for year {year}")
    return hours, raw / total


def _calibrate_gammas(anchor_hourly: dict[str, pd.DataFrame]) -> dict[str, tuple[float, float]]:
    """Estimate CDD/HDD response from reference anchors (floored OLS)."""
    out: dict[str, tuple[float, float]] = {}
    for anchor in ANCHOR_COUNTRIES:
        ref_year = ANCHOR_REFERENCE_YEARS[anchor]
        try:
            dem = anchor_hourly[anchor]
            dem = dem[dem["datetime"].dt.year == ref_year].copy()
            wx = load_era5_temperature(anchor, ref_year)
            merged = dem.merge(wx, on="datetime", how="inner")
            g_cdd, g_hdd = estimate_weather_gammas_from_anchor(
                merged[DEMAND_COL], merged["temp_c"]
            )
            # Floor so adaptation weather contrast remains material when OLS is weak.
            out[anchor] = (max(g_cdd, 0.020), max(g_hdd, 0.012))
        except Exception:  # noqa: BLE001
            out[anchor] = (0.035, 0.025)
    return out


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="REPSA V1 assign–adapt hourly demand generation."
    )
    parser.add_argument("--yearly", type=Path, default=YEARLY_CSV)
    parser.add_argument("--output-dir", type=Path, default=HOURLY_DIR)
    parser.add_argument("--min-year", type=int, default=2016)
    parser.add_argument("--max-year", type=int, default=2025)
    parser.add_argument("--only", type=str, default=None, help="Single country name")
    parser.add_argument("--backup", action="store_true", help="Write .bak before overwrite")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument(
        "--method",
        choices=("haversine", "climate", "full"),
        default="full",
        help="Anchor assignment rule (default: full multi-criteria).",
    )
    parser.add_argument(
        "--no-adapt",
        "--no-adjust",
        dest="no_adapt",
        action="store_true",
        help="Disable profile adaptation (assignment + annual scaling only).",
    )
    parser.add_argument(
        "--assignments-out",
        type=Path,
        default=PREPROCESS_ROOT / "charts" / "validation" / "anchor_country_assignments.csv",
    )
    parser.add_argument(
        "--diagnostics-out",
        type=Path,
        default=PREPROCESS_ROOT / "charts" / "validation" / "hourly_v1_generation_diagnostics.csv",
    )
    return parser.parse_args()


def main() -> int:
    args = _parse_args()
    normalize_all()

    yearly = pd.read_csv(args.yearly)
    features = pd.read_csv(FEATURES_CSV)
    features_idx = features.set_index("country")

    required = {
        "country",
        "year",
        "population",
        "electricity_demand (TWh)",
        "Access to electricity (% of total population)",
    }
    missing = required.difference(yearly.columns)
    if missing:
        raise KeyError(f"Yearly CSV missing columns: {sorted(missing)}")

    yearly = yearly.copy()
    yearly["year"] = pd.to_numeric(yearly["year"], errors="coerce").astype("Int64")
    yearly = yearly[
        (yearly["year"] >= args.min_year) & (yearly["year"] <= args.max_year)
    ].dropna(subset=["country", "year", "electricity_demand (TWh)"])

    countries = sorted(yearly["country"].unique())
    if args.only:
        countries = [c for c in countries if c.strip().casefold() == args.only.strip().casefold()]
        if not countries:
            raise ValueError(f"Country not found in yearly panel: {args.only}")

    anchor_hourly = _load_anchor_hourly()
    shape_tables = {
        anchor: _shape_lookup_table(anchor_hourly[anchor], ANCHOR_REFERENCE_YEARS[anchor])
        for anchor in ANCHOR_COUNTRIES
    }
    gammas = _calibrate_gammas(anchor_hourly)
    print("Weather gammas (CDD, HDD) by anchor:", {k: (round(v[0], 4), round(v[1], 4)) for k, v in gammas.items()})

    if args.dry_run:
        assignments_df = assign_anchors(method=args.method)
    else:
        assignments_df, _ = write_assignments(
            method=args.method,
            assignments_out=args.assignments_out,
        )
    if args.only:
        assignments_df = assignments_df[assignments_df["country"].isin(countries)]
    missing_countries = set(countries) - set(assignments_df["country"])
    if missing_countries:
        raise KeyError(f"No assignments for: {sorted(missing_countries)}")
    assign_idx = assignments_df.set_index("country")

    args.output_dir.mkdir(parents=True, exist_ok=True)
    diag_rows: list[dict] = []
    ok = 0
    for country in countries:
        row_a = assign_idx.loc[country]
        anchor = str(row_a["assigned_anchor"])
        feat_dist = float(row_a["feat_dist_to_assigned"]) if pd.notna(row_a.get("feat_dist_to_assigned")) else 0.0
        weights = shape_tables[anchor]
        gamma_cdd, gamma_hdd = gammas[anchor]

        feat = features_idx.loc[country] if country in features_idx.index else None
        access = float(feat["access_electricity_pct"]) if feat is not None else 50.0
        demand_pc = float(feat["demand_pc_kwh"]) if feat is not None else 300.0
        gdp = float(feat["gdp_pc_ppp_const"]) if feat is not None and pd.notna(feat.get("gdp_pc_ppp_const")) else None
        anchor_feat = features_idx.loc[anchor]
        anchor_access = float(anchor_feat["access_electricity_pct"])
        anchor_demand_pc = float(anchor_feat["demand_pc_kwh"])

        country_years = yearly[yearly["country"] == country].sort_values("year")
        parts = []
        for _, row in country_years.iterrows():
            year = int(row["year"])
            annual_mwh = float(row["electricity_demand (TWh)"]) * 1_000_000.0
            timestamps, baseline = _baseline_shares_for_year(year, weights)

            if args.no_adapt or country == anchor:
                shares = baseline
                diagnostics = {
                    "reshape_intensity": 0.0,
                    "climate_weight": float(row_a.get("climate_weight", 0.0)),
                    "feature_distance": 0.0 if country == anchor else feat_dist,
                    "gamma_cdd": gamma_cdd,
                    "gamma_hdd": gamma_hdd,
                    "weather_data_ok": 1.0,
                    "mod_mean": 1.0,
                    "mod_std": 0.0,
                }
            else:
                shares, diagnostics = adjust_hourly_shares(
                    baseline,
                    timestamps,
                    country=country,
                    anchor=anchor,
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

            demand = shares * annual_mwh
            # Conservation check
            cons_err = abs(demand.sum() - annual_mwh) / max(annual_mwh, 1e-9)
            parts.append(pd.DataFrame({"datetime": timestamps, DEMAND_COL: demand}))
            diag_rows.append(
                {
                    "country": country,
                    "year": year,
                    "assigned_anchor": anchor,
                    "method": METHOD_TAG if not args.no_adapt else "assignment_only",
                    "annual_mwh": annual_mwh,
                    "conservation_rel_err": cons_err,
                    **diagnostics,
                }
            )

        out = pd.concat(parts, ignore_index=True)
        pop_map = country_years.set_index("year")["population"].astype(float)
        access_map = country_years.set_index("year")[
            "Access to electricity (% of total population)"
        ].astype(float)
        out["year"] = out["datetime"].dt.year
        out["population"] = out["year"].map(pop_map)
        out["access_pct"] = out["year"].map(access_map)
        access_frac = out["access_pct"] / 100.0
        out[PER_CAPITA_COL] = np.where(
            out["population"] > 0,
            out[DEMAND_COL] / out["population"] * 1000.0,
            np.nan,
        )
        out[PER_CAPITA_WITH_ACCESS_COL] = np.where(
            (out["population"] > 0) & (access_frac > 0),
            out[DEMAND_COL] / (out["population"] * access_frac) * 1000.0,
            np.nan,
        )
        out["country"] = country
        out = out[
            [
                "datetime",
                "country",
                DEMAND_COL,
                PER_CAPITA_COL,
                PER_CAPITA_WITH_ACCESS_COL,
            ]
        ].copy()
        out["datetime"] = out["datetime"].dt.strftime("%Y-%m-%d %H:%M:%S")

        out_path = args.output_dir / _country_csv_name(country)
        if args.dry_run:
            print(f"[DRY] {country} -> {anchor} ({ANCHOR_REFERENCE_YEARS[anchor]}): {len(out)} rows")
            ok += 1
            continue

        if args.backup and out_path.is_file():
            shutil.copy2(out_path, out_path.with_suffix(out_path.suffix + ".bak"))
        out.to_csv(out_path, index=False)
        print(f"[OK]  {country} -> {anchor} ({ANCHOR_REFERENCE_YEARS[anchor]}): {len(out)} rows")
        ok += 1

    diag = pd.DataFrame(diag_rows)
    if not args.dry_run:
        args.diagnostics_out.parent.mkdir(parents=True, exist_ok=True)
        diag.to_csv(args.diagnostics_out, index=False)
        meta = {
            "method": METHOD_TAG if not args.no_adapt else "assignment_only",
            "profile_adaptation_enabled": not args.no_adapt,
            "assignment_method": args.method,
            "countries": ok,
            "mean_conservation_rel_err": float(diag["conservation_rel_err"].mean()) if len(diag) else None,
            "gammas": {k: {"cdd": v[0], "hdd": v[1]} for k, v in gammas.items()},
        }
        meta_path = args.diagnostics_out.with_suffix(".json")
        meta_path.write_text(json.dumps(meta, indent=2), encoding="utf-8")
        print(f"Diagnostics: {args.diagnostics_out}")
        print(f"Meta: {meta_path}")

    print(f"Done. Generated {ok}/{len(countries)} countries.")
    if not args.dry_run:
        print(f"Anchor assignments: {args.assignments_out}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
