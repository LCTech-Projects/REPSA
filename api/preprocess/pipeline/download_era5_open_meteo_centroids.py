"""Download ERA5-based hourly 2m temperature at REPSA country centroids.

Uses the Open-Meteo Historical Weather API (ERA5 reanalysis backend).
Official Copernicus CDS is not required; no local ~/.cdsapirc needed.

Outputs (gitignored raw tree):
  api/preprocess/data/raw/era5_open_meteo/<Country>.csv.gz
  columns: datetime_utc, temperature_2m_c, latitude, longitude, source

Also writes:
  api/preprocess/data/raw/era5_open_meteo/manifest.csv

Run from repo root:
  python api/preprocess/pipeline/download_era5_open_meteo_centroids.py
  python api/preprocess/pipeline/download_era5_open_meteo_centroids.py --start 2016-01-01 --end 2025-12-31
  python api/preprocess/pipeline/download_era5_open_meteo_centroids.py --only Kenya
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

import pandas as pd
import requests

PREPROCESS_ROOT = Path(__file__).resolve().parents[1]
API_ROOT = PREPROCESS_ROOT.parent
sys.path.insert(0, str(API_ROOT))

from preprocess.pipeline.country_centroids import COUNTRY_CENTROIDS  # noqa: E402

OUT_DIR = PREPROCESS_ROOT / "data" / "raw" / "era5_open_meteo"
ARCHIVE_URL = "https://archive-api.open-meteo.com/v1/archive"
SOURCE_LABEL = "open-meteo-archive-era5"


def _parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Download ERA5 hourly temp at country centroids via Open-Meteo.")
    p.add_argument("--start", default="2016-01-01")
    p.add_argument("--end", default="2025-12-31")
    p.add_argument("--only", default=None, help="Single country name (exact REPSA panel name)")
    p.add_argument("--sleep", type=float, default=1.0, help="Pause between country requests (seconds)")
    p.add_argument("--force", action="store_true", help="Re-download even if output exists")
    return p.parse_args()


def _safe_stem(country: str) -> str:
    return country.replace("/", "-").replace("'", "")


def fetch_country(
    country: str,
    lat: float,
    lon: float,
    start: str,
    end: str,
    session: requests.Session,
) -> pd.DataFrame:
    params = {
        "latitude": lat,
        "longitude": lon,
        "start_date": start,
        "end_date": end,
        "hourly": "temperature_2m",
        "timezone": "UTC",
    }
    last_err: Exception | None = None
    for attempt in range(1, 4):
        try:
            resp = session.get(ARCHIVE_URL, params=params, timeout=(30, 300))
            resp.raise_for_status()
            payload = resp.json()
            hourly = payload["hourly"]
            df = pd.DataFrame(
                {
                    "datetime_utc": hourly["time"],
                    "temperature_2m_c": hourly["temperature_2m"],
                }
            )
            df["datetime_utc"] = pd.to_datetime(df["datetime_utc"], utc=True)
            df["latitude"] = float(payload.get("latitude", lat))
            df["longitude"] = float(payload.get("longitude", lon))
            df["country"] = country
            df["source"] = SOURCE_LABEL
            return df
        except Exception as exc:  # noqa: BLE001
            last_err = exc
            time.sleep(2.0 * attempt)
    assert last_err is not None
    raise last_err


def main() -> int:
    args = _parse_args()
    OUT_DIR.mkdir(parents=True, exist_ok=True)

    countries = dict(COUNTRY_CENTROIDS)
    if args.only:
        if args.only not in countries:
            raise SystemExit(f"Unknown country {args.only!r}. Expected one of: {sorted(countries)}")
        countries = {args.only: countries[args.only]}

    session = requests.Session()
    session.headers.update({"User-Agent": "REPSA-preprocess/1.0 (ERA5 via Open-Meteo)"})

    rows = []
    for i, (country, (lat, lon)) in enumerate(sorted(countries.items()), start=1):
        out_path = OUT_DIR / f"{_safe_stem(country)}.csv.gz"
        if out_path.exists() and not args.force:
            print(f"[{i}/{len(countries)}] skip existing {out_path.name}")
            existing = pd.read_csv(out_path, parse_dates=["datetime_utc"])
            rows.append(
                {
                    "country": country,
                    "path": str(out_path.relative_to(PREPROCESS_ROOT)),
                    "rows": len(existing),
                    "start": str(existing["datetime_utc"].min()),
                    "end": str(existing["datetime_utc"].max()),
                    "status": "cached",
                }
            )
            continue

        print(f"[{i}/{len(countries)}] fetching {country} ({lat}, {lon}) {args.start}..{args.end}")
        try:
            df = fetch_country(country, lat, lon, args.start, args.end, session)
            df.to_csv(out_path, index=False, compression="gzip")
            rows.append(
                {
                    "country": country,
                    "path": str(out_path.relative_to(PREPROCESS_ROOT)),
                    "rows": len(df),
                    "start": str(df["datetime_utc"].min()),
                    "end": str(df["datetime_utc"].max()),
                    "status": "downloaded",
                }
            )
            print(f"  wrote {out_path.name}: {len(df):,} hours")
        except Exception as exc:  # noqa: BLE001
            rows.append(
                {
                    "country": country,
                    "path": "",
                    "rows": 0,
                    "start": "",
                    "end": "",
                    "status": f"error: {exc}",
                }
            )
            print(f"  ERROR {country}: {exc}")

        if i < len(countries):
            time.sleep(args.sleep)

    manifest = pd.DataFrame(rows).sort_values("country")
    manifest_path = OUT_DIR / "manifest.csv"
    manifest.to_csv(manifest_path, index=False)
    print(f"Wrote manifest: {manifest_path}")
    print(manifest["status"].value_counts().to_string())
    return 0 if not manifest["status"].astype(str).str.startswith("error").any() else 1


if __name__ == "__main__":
    raise SystemExit(main())
