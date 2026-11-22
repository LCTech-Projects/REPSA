"""Profile adaptation for hourly demand reconstruction (REPSA V1).

Starts from an assigned anchor's normalized hourly shares and applies a
multiplicative reshape whose *intensity* rises with feature-space distance
to the anchor and whose *direction* follows calendar, socioeconomic, and
climate (ERA5) drivers. Climate response is scaled by a continuous
socioeconomic climate weight. Self-anchors (distance ~ 0) are preserved.

After adaptation, shares are renormalized so annual energy conservation
holds when scaled to E_ann.
"""

from __future__ import annotations

import math
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

PREPROCESS_ROOT = Path(__file__).resolve().parents[1]
API_ROOT = PREPROCESS_ROOT.parent
ERA5_DIR = PREPROCESS_ROOT / "data" / "raw" / "era5_open_meteo"

# Smooth intensity: kappa = 1 - exp(-d / TAU). At d=TAU, kappa ≈ 0.63.
FEATURE_DIST_TAU = 1.0
# Temperature thresholds (°C) for simple CDD/HDD proxies.
CDD_THRESHOLD_C = 22.0
HDD_THRESHOLD_C = 18.0
# Default weather response if anchor calibration fails (fractional share change per °C-equivalent).
DEFAULT_GAMMA_CDD = 0.035
DEFAULT_GAMMA_HDD = 0.025
# Cap multiplicative modulators to avoid pathological spikes.
MOD_CLIP = (0.45, 2.25)
# Extra gain so adaptation effects are visible after intensity blending.
MODULATOR_GAIN = 2.25
EPS = 1e-12


def climate_weight(
    access_pct: float | None,
    demand_pc_kwh: float | None,
    gdp_pc_ppp: float | None = None,
) -> float:
    """Continuous [0, 1] climate influence from socioeconomic capacity.

    High access and non-trivial per-capita demand raise the weight; GDP
    provides a soft assist. Not a binary gate.
    """

    def _sigmoid(x: float, center: float, scale: float) -> float:
        return 1.0 / (1.0 + math.exp(-(x - center) / scale))

    if access_pct is None or (isinstance(access_pct, float) and math.isnan(access_pct)):
        w_access = 0.0
    else:
        w_access = _sigmoid(float(access_pct), center=65.0, scale=12.0)

    if demand_pc_kwh is None or (isinstance(demand_pc_kwh, float) and math.isnan(demand_pc_kwh)):
        w_demand = 0.0
    else:
        w_demand = _sigmoid(float(demand_pc_kwh), center=500.0, scale=250.0)

    if gdp_pc_ppp is None or (isinstance(gdp_pc_ppp, float) and math.isnan(gdp_pc_ppp)):
        w_gdp = 0.5
    else:
        w_gdp = _sigmoid(float(gdp_pc_ppp), center=5000.0, scale=2500.0)

    # Geometric-style combine so any low factor pulls weight down.
    w = (w_access ** 0.45) * (w_demand ** 0.45) * (w_gdp ** 0.10)
    return float(np.clip(w, 0.0, 1.0))


def reshape_intensity(feature_distance: float | None, tau: float = FEATURE_DIST_TAU) -> float:
    """How strongly profile adaptation may reshape the baseline (0 = preserve)."""
    if feature_distance is None or (isinstance(feature_distance, float) and math.isnan(feature_distance)):
        return 0.0
    d = max(0.0, float(feature_distance))
    return float(1.0 - math.exp(-d / max(tau, EPS)))


def _era5_path(country: str) -> Path:
    stem = country.replace("/", "-").replace("'", "")
    return ERA5_DIR / f"{stem}.csv.gz"


def load_era5_temperature(country: str, year: int | None = None) -> pd.DataFrame:
    """Load ERA5 2 m temperature converted to the country's local civil time.

    Open-Meteo archives are stored as UTC. Anchor demand series and reconstructed
    calendars use local civil hours (naive timestamps). Converting here keeps
    weather modulators and hour-of-day indicators on the same clock.
    """
    path = _era5_path(country)
    if not path.is_file():
        raise FileNotFoundError(f"ERA5 centroid temperature missing for {country}: {path}")
    import sys

    if str(API_ROOT) not in sys.path:
        sys.path.insert(0, str(API_ROOT))
    from preprocess.pipeline.country_centroids import COUNTRY_TIMEZONES

    if country not in COUNTRY_TIMEZONES:
        raise KeyError(f"No IANA timezone mapping for {country}")
    df = pd.read_csv(path, parse_dates=["datetime_utc"])
    utc = pd.to_datetime(df["datetime_utc"], utc=True, errors="coerce")
    local = utc.dt.tz_convert(ZoneInfo(COUNTRY_TIMEZONES[country]))
    df = pd.DataFrame(
        {
            "datetime": local.dt.tz_localize(None),
            "temp_c": pd.to_numeric(df["temperature_2m_c"], errors="coerce"),
        }
    )
    if year is not None:
        df = df[df["datetime"].dt.year == int(year)].copy()
    # After timezone conversion:
    # - autumn DST fold-backs can duplicate a local civil hour (keep last UTC mapping);
    # - spring-forward skips a local hour;
    # - UTC archive windows can omit the first local hours of 1 Jan in eastern zones.
    # Downstream merges onto the naive 8760/8784 demand grid fill any remaining gaps
    # with the country-year mean temperature before CDD/HDD construction.
    df = df.dropna(subset=["datetime", "temp_c"]).sort_values("datetime")
    df = df.drop_duplicates(subset=["datetime"], keep="last")
    return df.reset_index(drop=True)


def _cdd_hdd(temp: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    cdd = np.maximum(0.0, temp - CDD_THRESHOLD_C)
    hdd = np.maximum(0.0, HDD_THRESHOLD_C - temp)
    return cdd, hdd


def estimate_weather_gammas_from_anchor(
    demand_mwh: pd.Series,
    temp_c: pd.Series,
) -> tuple[float, float]:
    """Light calibration of CDD/HDD share response from one measured series."""
    y = demand_mwh.to_numpy(dtype=float)
    t = temp_c.to_numpy(dtype=float)
    if len(y) < 24 * 30 or len(y) != len(t):
        return DEFAULT_GAMMA_CDD, DEFAULT_GAMMA_HDD
    # Use relative deviation from mean load vs CDD/HDD.
    y_rel = (y / (y.mean() + EPS)) - 1.0
    cdd, hdd = _cdd_hdd(t)
    # Simple OLS with two regressors, no intercept on relative form.
    X = np.column_stack([cdd, hdd])
    try:
        coef, *_ = np.linalg.lstsq(X, y_rel, rcond=None)
        gamma_cdd = float(np.clip(coef[0], 0.0, 0.12))
        gamma_hdd = float(np.clip(coef[1], 0.0, 0.12))
        if gamma_cdd < 1e-4 and gamma_hdd < 1e-4:
            return DEFAULT_GAMMA_CDD, DEFAULT_GAMMA_HDD
        return gamma_cdd, gamma_hdd
    except np.linalg.LinAlgError:
        return DEFAULT_GAMMA_CDD, DEFAULT_GAMMA_HDD


def _structural_gap(
    access_pct: float,
    anchor_access_pct: float,
    demand_pc_kwh: float,
    anchor_demand_pc_kwh: float,
) -> float:
    """Socioeconomic contrast vs anchor in [-1, 1]-ish units."""
    access_gap = (float(access_pct) - float(anchor_access_pct)) / 100.0
    demand_gap = np.log1p(max(float(demand_pc_kwh), 0.0)) - np.log1p(
        max(float(anchor_demand_pc_kwh), 0.0)
    )
    return float(0.65 * access_gap + 0.35 * float(np.clip(demand_gap / 2.0, -1.0, 1.0)))


def _calendar_modulator(
    index: pd.DatetimeIndex,
    access_pct: float,
    anchor_access_pct: float,
    demand_pc_kwh: float,
    anchor_demand_pc_kwh: float,
) -> np.ndarray:
    """Weekday / hour-of-day reshaping from socio contrast to the anchor."""
    struct = _structural_gap(
        access_pct, anchor_access_pct, demand_pc_kwh, anchor_demand_pc_kwh
    )

    hod = index.hour.to_numpy()
    dow = index.dayofweek.to_numpy()  # Mon=0
    evening = ((hod >= 17) & (hod <= 21)).astype(float)
    morning = ((hod >= 7) & (hod <= 9)).astype(float)
    night = ((hod >= 1) & (hod <= 5)).astype(float)
    weekend = (dow >= 5).astype(float)
    # Stronger evening / weaker night when more electrified than anchor.
    diurnal = 0.22 * struct * (1.15 * evening + 0.35 * morning - night)
    weekly = -0.10 * struct * weekend
    return 1.0 + diurnal + weekly


def adjust_hourly_shares(
    baseline_shares: np.ndarray,
    timestamps: pd.DatetimeIndex,
    *,
    country: str,
    anchor: str,
    feature_distance: float,
    access_pct: float,
    demand_pc_kwh: float,
    gdp_pc_ppp: float | None,
    anchor_access_pct: float,
    anchor_demand_pc_kwh: float,
    gamma_cdd: float,
    gamma_hdd: float,
    year: int,
) -> tuple[np.ndarray, dict[str, float]]:
    """Return renormalized shares and diagnostics."""
    if len(baseline_shares) != len(timestamps):
        raise ValueError("baseline_shares and timestamps length mismatch")

    kappa = reshape_intensity(feature_distance)
    w_clim = climate_weight(access_pct, demand_pc_kwh, gdp_pc_ppp)
    cal = _calendar_modulator(
        timestamps,
        access_pct,
        anchor_access_pct,
        demand_pc_kwh,
        anchor_demand_pc_kwh,
    )

    # Weather: country CDD/HDD anomalies vs its own annual mean, plus contrast
    # to the assigned anchor's climate in the same year.
    try:
        country_temp = load_era5_temperature(country, year)
        anchor_temp = load_era5_temperature(anchor, year)
        c_map = country_temp.set_index("datetime")["temp_c"]
        a_map = anchor_temp.set_index("datetime")["temp_c"]
        c_t = timestamps.map(c_map).to_numpy(dtype=float)
        a_t = timestamps.map(a_map).to_numpy(dtype=float)
        if np.isnan(c_t).any():
            fill = np.nanmean(c_t)
            c_t = np.where(np.isnan(c_t), fill if not np.isnan(fill) else 25.0, c_t)
        if np.isnan(a_t).any():
            fill = np.nanmean(a_t)
            a_t = np.where(np.isnan(a_t), fill if not np.isnan(fill) else 25.0, a_t)
        c_cdd, c_hdd = _cdd_hdd(c_t)
        a_cdd, a_hdd = _cdd_hdd(a_t)
        cdd_anom = c_cdd - float(np.mean(c_cdd))
        hdd_anom = c_hdd - float(np.mean(c_hdd))
        cdd_vs_anchor = c_cdd - a_cdd
        hdd_vs_anchor = c_hdd - a_hdd
        weather = 1.0 + w_clim * (
            gamma_cdd * (0.65 * cdd_anom + 0.35 * cdd_vs_anchor)
            + gamma_hdd * (0.65 * hdd_anom + 0.35 * hdd_vs_anchor)
        )
        weather_ok = 1.0
    except FileNotFoundError:
        weather = np.ones(len(timestamps), dtype=float)
        weather_ok = 0.0

    # Full modulator, then blend toward 1 by intensity (self-anchor => identity).
    raw_mod = cal * weather
    raw_mod = 1.0 + MODULATOR_GAIN * (raw_mod - 1.0)
    mod = 1.0 + kappa * (raw_mod - 1.0)
    mod = np.clip(mod, MOD_CLIP[0], MOD_CLIP[1])

    adjusted = np.asarray(baseline_shares, dtype=float) * mod
    adjusted = np.clip(adjusted, 0.0, None)
    total = adjusted.sum()
    if total <= EPS:
        adjusted = np.asarray(baseline_shares, dtype=float)
        total = adjusted.sum()
    shares = adjusted / total

    diagnostics = {
        "reshape_intensity": kappa,
        "climate_weight": w_clim,
        "feature_distance": float(feature_distance) if feature_distance is not None else float("nan"),
        "gamma_cdd": float(gamma_cdd),
        "gamma_hdd": float(gamma_hdd),
        "weather_data_ok": weather_ok,
        "mod_mean": float(np.mean(mod)),
        "mod_std": float(np.std(mod)),
    }
    return shares, diagnostics
