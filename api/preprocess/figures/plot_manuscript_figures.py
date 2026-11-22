"""Generate manuscript result figures from released V1 outputs.

Produces:
  charts/paper/multi_anchor_diurnal.png
  charts/paper/heldout_transfer_summary.png

Run from repo root:
  python api/preprocess/figures/plot_manuscript_figures.py
"""

from __future__ import annotations

import sys
from pathlib import Path

import matplotlib as mpl
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

API_ROOT = Path(__file__).resolve().parents[2]
PREPROCESS_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(API_ROOT))

from preprocess.figures.paper_style import apply_paper_rc, clear_grid  # noqa: E402

HOURLY_DIR = API_ROOT / "data" / "historical" / "hourly"
PAPER_DIR = PREPROCESS_ROOT / "charts" / "paper"
VAL_DIR = PREPROCESS_ROOT / "charts" / "validation"
HELDOUT_CSV = VAL_DIR / "hourly_v1_heldout_anchor_transfer.csv"
DEMAND_COL = "electricity_demand (MWh)"

# One non-anchor showcase country per assigned reference (V1 assignments).
SHOWCASE = (
    {"country": "Kenya", "anchor": "Nigeria", "color": "#E67E22"},
    {"country": "Egypt", "anchor": "Algeria", "color": "#27AE60"},
    {"country": "Namibia", "anchor": "South Africa", "color": "#2980B9"},
)
SHOWCASE_YEAR = 2023

ANCHOR_ORDER = ("Algeria", "Nigeria", "South Africa")
PAIR_COLORS = {
    "full": "#2C3E50",
    "none": "#95A5A6",
}


def _load_hourly(country: str, year: int) -> pd.DataFrame:
    path = HOURLY_DIR / f"{country.replace(' ', '_')}.csv"
    if not path.is_file():
        # Fallback for apostrophes / hyphens already in filenames.
        matches = list(HOURLY_DIR.glob(f"{country}*.csv"))
        if not matches:
            raise FileNotFoundError(path)
        path = matches[0]
    df = pd.read_csv(path, parse_dates=["datetime"])
    out = df[df["datetime"].dt.year == year].copy()
    if out.empty:
        raise ValueError(f"No {year} rows for {country} in {path}")
    out["hour"] = out["datetime"].dt.hour
    out["mw"] = pd.to_numeric(out[DEMAND_COL], errors="coerce")
    return out.dropna(subset=["mw"])


def _mean_diurnal_share(df: pd.DataFrame) -> pd.Series:
    """Mean hour-of-day profile normalized to unit mean (shape comparison)."""
    by_hour = df.groupby("hour")["mw"].mean().reindex(range(24))
    if by_hour.isna().any():
        raise ValueError("Incomplete diurnal profile")
    return by_hour / by_hour.mean()


def plot_multi_anchor_diurnal(out_path: Path) -> Path:
    apply_paper_rc()
    # Fixed margins + disable paper_style tight bbox (it crops y-label/legend).
    fig, ax = plt.subplots(figsize=(7.2, 4.2))
    hours = np.arange(24)

    for spec in SHOWCASE:
        df = _load_hourly(spec["country"], SHOWCASE_YEAR)
        share = _mean_diurnal_share(df)
        ax.plot(
            hours,
            share.to_numpy(),
            color=spec["color"],
            lw=2.0,
            label=f"{spec['country']} ({spec['anchor']})",
        )

    ax.set_xlim(0, 23)
    ax.set_xticks([0, 6, 12, 18, 23])
    ax.set_xlabel("Hour of day")
    ax.set_ylabel("Normalized mean diurnal demand", labelpad=8)
    ax.legend(loc="upper left", frameon=False, fontsize=9)
    clear_grid(ax)
    fig.subplots_adjust(left=0.11, right=0.98, top=0.96, bottom=0.12)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with mpl.rc_context({"savefig.bbox": "standard", "savefig.pad_inches": 0.1}):
        fig.savefig(out_path, dpi=300)
    plt.close(fig)
    return out_path


def _pair_label(truth: str, donor: str) -> str:
    short = {
        "South Africa": "ZA",
        "Nigeria": "NG",
        "Algeria": "DZ",
    }
    return f"{short[truth]}←{short[donor]}"


def plot_heldout_summary(out_path: Path) -> Path:
    apply_paper_rc()
    df = pd.read_csv(HELDOUT_CSV)
    held = df[df["transfer_type"] == "held_out"].copy()
    # Stable display order: Algeria targets, then South Africa, then Nigeria.
    order_truth = ["Algeria", "South Africa", "Nigeria"]
    order_donor = ["South Africa", "Nigeria", "Algeria"]
    rows = []
    for truth in order_truth:
        for donor in order_donor:
            if donor == truth:
                continue
            for adapt in ("none", "full"):
                hit = held[
                    (held["truth_country"] == truth)
                    & (held["donor_anchor"] == donor)
                    & (held["adaptation"] == adapt)
                ]
                if hit.empty:
                    continue
                r = hit.iloc[0]
                rows.append(
                    {
                        "pair": _pair_label(truth, donor),
                        "adaptation": adapt,
                        "hourly_r": float(r["hourly_pearson_r"]),
                        "diurnal_r": float(r["diurnal_pearson_r"]),
                        "monthly_r": float(r["monthly_pearson_r"]),
                    }
                )
    plot_df = pd.DataFrame(rows)
    pairs = list(dict.fromkeys(plot_df["pair"].tolist()))
    x = np.arange(len(pairs))
    width = 0.38

    fig, axes = plt.subplots(1, 3, figsize=(9.8, 3.0), sharey=False)
    metrics = ("hourly_r", "diurnal_r", "monthly_r")
    panel_labels = ("(a)", "(b)", "(c)")
    for ax, col, label in zip(axes, metrics, panel_labels):
        none_vals = [
            float(plot_df[(plot_df["pair"] == p) & (plot_df["adaptation"] == "none")][col].iloc[0])
            for p in pairs
        ]
        full_vals = [
            float(plot_df[(plot_df["pair"] == p) & (plot_df["adaptation"] == "full")][col].iloc[0])
            for p in pairs
        ]
        ax.bar(x - width / 2, none_vals, width, color=PAIR_COLORS["none"], label="Unadapted")
        ax.bar(x + width / 2, full_vals, width, color=PAIR_COLORS["full"], label="Full adapt")
        ax.axhline(0.0, color="0.5", lw=0.8)
        ax.set_xticks(x)
        ax.set_xticklabels(pairs, rotation=35, ha="right", fontsize=8)
        ax.set_title(label, fontsize=10)
        clear_grid(ax)

    axes[0].set_ylabel("Correlation")
    handles, labels = axes[0].get_legend_handles_labels()
    fig.tight_layout()
    fig.legend(
        handles,
        labels,
        loc="upper center",
        ncol=2,
        frameon=False,
        bbox_to_anchor=(0.5, -0.02),
    )
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_path, bbox_inches="tight")
    plt.close(fig)
    return out_path


def main() -> None:
    diurnal = plot_multi_anchor_diurnal(PAPER_DIR / "multi_anchor_diurnal.png")
    heldout = plot_heldout_summary(PAPER_DIR / "heldout_transfer_summary.png")
    print(f"Wrote {diurnal}")
    print(f"Wrote {heldout}")


if __name__ == "__main__":
    main()
