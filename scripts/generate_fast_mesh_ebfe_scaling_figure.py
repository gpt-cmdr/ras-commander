"""Generate the fast-mesh 0.1.0 eBFE thread-scaling and peak-memory figures.

Renders the 4-panel documentation chart (Wall time vs threads, Speedup vs
HEC-RAS 7.0.1, Parallel efficiency, and Peak memory vs threads) plus optional
social-media exports (1200x627 LinkedIn, 1600x900 X, 1080x1080 square) outside
the repository.

All values are measured medians (n = 5 interleaved rounds after 1 discarded
warm-up round) recorded on 2026-12-03/04 on quiet Windows 11 host CLB-04
(Intel Xeon W-1370P, 8C/8T @ 3.60 GHz, 24 GB RAM, B: virtio-SCSI NVMe) using
published PyPI ``ras-commander-fast-mesh 0.1.0`` (``a46d6774``) and native
HEC-RAS 7.0.1 terrain-less geometry preprocessing launched through RAS
Commander (``GeomPreprocessor.run_geometry_preprocessor``,
``native_worker_threads=1``).

Provenance of the six public areas (generic public labels used in figures):
- ``be_g01`` -> "BaldEagle g01 (87k)": HEC RasExamples BaldEagleCrkMulti2D g01
  (87,039 real cells, stored seeds).
- ``sg505_g06`` -> "Texas eBFE area A (291k)": public FEMA eBFE / TWDB BLE
  Texas HUC8 12070205 (area 1207020505, LBSG_505 g06, 291,423 real cells).
- ``sg504_g05`` -> "Texas eBFE area B (404k)": public FEMA eBFE / TWDB BLE
  Texas HUC8 12070205 (area 1207020504, LBSG_504 g05, 403,801 real cells).
- ``dmf3_g01`` -> "Texas eBFE area C (440k)*": public FEMA eBFE / TWDB BLE
  Texas HUC8 12050004 (area DMF_3, DMF3 g01, 440,086 real cells; 1 internal
  SA/2D bridge connection; run with ``--hdf standalone --source-hdf`` for
  15/15 byte-identical tables).
- ``dmf2_g01`` -> "Texas eBFE area D (461k)*": public FEMA eBFE / TWDB BLE
  Texas HUC8 12050004 (area DMF2_Mesh, DMF2 g01, 460,815 real cells; 4 internal
  SA/2D bridge connections; run with ``--hdf standalone --source-hdf`` for
  15/15 byte-identical tables).
- ``cummins_g01`` -> "Cummins2D eBFE (1.51M)": public FEMA eBFE Texas HUC8
  12090301 (Cummins2D 200 ft g01, 1,511,766 real cells).

Every area x thread count (30/30 combinations) verified 15/15 byte-identical
against HEC-RAS 7.0.1 and cross-thread byte-deterministic across 1..8 threads.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any, Dict, List, Sequence, Tuple

import matplotlib

matplotlib.use("Agg")
import matplotlib.lines as mlines
import matplotlib.pyplot as plt
import matplotlib.ticker as mticker
import numpy as np
from PIL import Image


# RAS Commander / Okabe-Ito colorblind-safe palette on opaque white card
# so figures remain crisp in both light and dark MkDocs themes.
NAVY = "#05386B"
SLATE_DARK = "#1E293B"
SLATE_MID = "#475569"
SLATE_MUTED = "#64748B"
GRID_COLOR = "#E2E8F0"
BORDER_COLOR = "#CBD5E1"
BG_CARD = "#FFFFFF"
BG_SUBTLE = "#F8FAFC"

THREADS = [1, 2, 4, 6, 8]

# Style order: smallest to largest cell count, with Cummins2D 1.51M highlighted
# in brand rust as the primary visual anchor.
CASE_STYLES: List[Dict[str, Any]] = [
    {
        "id": "be_g01",
        "label": "BaldEagle g01 (87k)",
        "short": "87k",
        "color": "#475569",
        "marker": "o",
        "lw": 1.9,
        "ms": 5.5,
        "zorder": 3,
    },
    {
        "id": "sg505_g06",
        "label": "Texas eBFE area A (291k)",
        "short": "Area A",
        "color": "#0B93C7",
        "marker": "s",
        "lw": 2.0,
        "ms": 5.5,
        "zorder": 4,
    },
    {
        "id": "sg504_g05",
        "label": "Texas eBFE area B (404k)",
        "short": "Area B",
        "color": "#1E8E62",
        "marker": "^",
        "lw": 2.0,
        "ms": 6.0,
        "zorder": 5,
    },
    {
        "id": "dmf3_g01",
        "label": "Texas eBFE area C (440k)*",
        "short": "Area C*",
        "color": "#D97706",
        "marker": "D",
        "lw": 2.0,
        "ms": 5.2,
        "zorder": 6,
    },
    {
        "id": "dmf2_g01",
        "label": "Texas eBFE area D (461k)*",
        "short": "Area D*",
        "color": "#7B3FBF",
        "marker": "v",
        "lw": 2.0,
        "ms": 6.0,
        "zorder": 7,
    },
    {
        "id": "cummins_g01",
        "label": "Cummins2D eBFE (1.51M)",
        "short": "1.51M",
        "color": "#C84B14",
        "marker": "o",
        "lw": 2.7,
        "ms": 6.5,
        "zorder": 8,
    },
]

# Embedded verified dataset from CLB-04 quiet-host benchmark (2026-12-03/04).
# Units: wall time in seconds; peak memory in GiB (1 GiB = 1,024 MiB = 2^30 bytes).
MEASURED_CLB04_20261203: Dict[str, Any] = {
    "be_g01": {
        "cells": 87039,
        "hec_s": 13.991,
        "hec_gib": 0.3329,
        "fm_s": {1: 0.727, 2: 0.626, 4: 0.494, 6: 0.476, 8: 0.482},
        "fm_min_s": {1: 0.723, 2: 0.609, 4: 0.493, 6: 0.474, 8: 0.478},
        "fm_max_s": {1: 0.756, 2: 0.642, 4: 0.507, 6: 0.540, 8: 0.551},
        "fm_gib": {1: 0.0764, 2: 0.0913, 4: 0.0903, 6: 0.0899, 8: 0.0904},
    },
    "sg505_g06": {
        "cells": 291423,
        "hec_s": 48.221,
        "hec_gib": 0.6299,
        "fm_s": {1: 4.177, 2: 3.383, 4: 2.461, 6: 2.187, 8: 2.105},
        "fm_min_s": {1: 4.138, 2: 3.371, 4: 2.455, 6: 2.183, 8: 2.082},
        "fm_max_s": {1: 4.180, 2: 3.420, 4: 2.503, 6: 2.222, 8: 2.181},
        "fm_gib": {1: 0.2897, 2: 0.3424, 4: 0.3391, 6: 0.3377, 8: 0.3389},
    },
    "sg504_g05": {
        "cells": 403801,
        "hec_s": 70.670,
        "hec_gib": 0.7999,
        "fm_s": {1: 6.101, 2: 5.038, 4: 3.661, 6: 3.300, 8: 3.140},
        "fm_min_s": {1: 6.056, 2: 5.006, 4: 3.656, 6: 3.286, 8: 3.107},
        "fm_max_s": {1: 6.143, 2: 5.073, 4: 3.709, 6: 3.408, 8: 3.160},
        "fm_gib": {1: 0.4121, 2: 0.4921, 4: 0.5035, 6: 0.5062, 8: 0.5026},
    },
    "dmf3_g01": {
        "cells": 440086,
        "hec_s": 154.945,
        "hec_gib": 1.0294,
        "fm_s": {1: 8.875, 2: 7.357, 4: 6.142, 6: 5.752, 8: 5.606},
        "fm_min_s": {1: 8.798, 2: 7.266, 4: 6.108, 6: 5.674, 8: 5.572},
        "fm_max_s": {1: 8.967, 2: 7.411, 4: 6.240, 6: 5.918, 8: 5.833},
        "fm_gib": {1: 1.1894, 2: 1.1905, 4: 1.1906, 6: 1.1906, 8: 1.1905},
    },
    "dmf2_g01": {
        "cells": 460815,
        "hec_s": 180.176,
        "hec_gib": 1.0013,
        "fm_s": {1: 8.240, 2: 6.836, 4: 5.463, 6: 5.082, 8: 4.992},
        "fm_min_s": {1: 8.186, 2: 6.640, 4: 5.333, 6: 5.060, 8: 4.906},
        "fm_max_s": {1: 9.112, 2: 7.020, 4: 5.638, 6: 5.112, 8: 5.180},
        "fm_gib": {1: 0.7774, 2: 0.7781, 4: 0.7785, 6: 0.7787, 8: 0.7786},
    },
    "cummins_g01": {
        "cells": 1511766,
        "hec_s": 178.279,
        "hec_gib": 1.9808,
        "fm_s": {1: 16.000, 2: 12.566, 4: 9.024, 6: 7.991, 8: 7.610},
        "fm_min_s": {1: 15.924, 2: 12.529, 4: 8.997, 6: 7.915, 8: 7.547},
        "fm_max_s": {1: 16.494, 2: 12.886, 4: 9.053, 6: 8.107, 8: 7.697},
        "fm_gib": {1: 1.1640, 2: 1.4285, 4: 1.3968, 6: 1.3799, 8: 1.3718},
    },
}


def load_summary(summary_path: Path | None) -> Dict[str, Any]:
    """Load dataset from a raw benchmark summary.json or return embedded data."""
    if summary_path is None:
        return MEASURED_CLB04_20261203
    raw = json.loads(summary_path.read_text(encoding="utf-8"))
    out: Dict[str, Any] = {}
    for st in CASE_STYLES:
        cid = st["id"]
        c = raw["cases"][cid]
        out[cid] = {
            "cells": int(c["cells"]),
            "hec_s": float(c["hec701"]["median_s"]),
            "hec_gib": float(c["hec701"]["median_peak_gb"]),
            "fm_s": {int(k): float(v["median_s"]) for k, v in c["fast_mesh"].items()},
            "fm_min_s": {int(k): float(v["min_s"]) for k, v in c["fast_mesh"].items()},
            "fm_max_s": {int(k): float(v["max_s"]) for k, v in c["fast_mesh"].items()},
            "fm_gib": {int(k): float(v["median_peak_gb"]) for k, v in c["fast_mesh"].items()},
        }
    return out


def spread_labels_linear(
    items: List[Tuple[float, str, str]],
    min_gap: float,
    y_min: float,
    y_max: float,
) -> List[Tuple[float, float, str, str]]:
    """Adjust vertical label positions in linear space to avoid overlaps.

    Returns list of ``(y_orig, y_placed, text, color)``.
    """
    ordered = sorted(items, key=lambda x: x[0])
    ys = [x[0] for x in ordered]
    # Forward push
    for i in range(1, len(ys)):
        if ys[i] - ys[i - 1] < min_gap:
            ys[i] = ys[i - 1] + min_gap
    # Pull back inside upper bound
    if ys and ys[-1] > y_max:
        shift = ys[-1] - y_max
        ys = [y - shift for y in ys]
        for i in range(len(ys) - 2, -1, -1):
            if ys[i + 1] - ys[i] < min_gap:
                ys[i] = ys[i + 1] - min_gap
    # Clamp bottom
    if ys and ys[0] < y_min:
        shift = y_min - ys[0]
        ys = [y + shift for y in ys]
        for i in range(1, len(ys)):
            if ys[i] - ys[i - 1] < min_gap:
                ys[i] = ys[i - 1] + min_gap
    return [
        (ordered[i][0], ys[i], ordered[i][1], ordered[i][2])
        for i in range(len(ordered))
    ]


def spread_labels_log(
    items: List[Tuple[float, str, str]],
    min_log_gap: float,
    y_min: float,
    y_max: float,
) -> List[Tuple[float, float, str, str]]:
    """Adjust vertical label positions in log10 space to avoid overlaps."""
    log_items = [(float(np.log10(y)), txt, col) for y, txt, col in items]
    placed = spread_labels_linear(
        log_items, min_log_gap, float(np.log10(y_min)), float(np.log10(y_max))
    )
    return [(10.0**yo, 10.0**yp, txt, col) for yo, yp, txt, col in placed]


def style_axes(ax: plt.Axes, font_scale: float) -> None:
    ax.set_facecolor(BG_SUBTLE)
    ax.grid(True, which="major", color=GRID_COLOR, linewidth=0.8, zorder=0)
    ax.grid(True, which="minor", color="#EEF2F6", linewidth=0.5, zorder=0)
    ax.set_xticks(THREADS)
    ax.set_xticklabels([str(t) for t in THREADS], fontsize=9.0 * font_scale, color=SLATE_DARK)
    ax.tick_params(axis="y", labelsize=8.8 * font_scale, colors=SLATE_DARK)
    for sp in ("top", "right"):
        ax.spines[sp].set_visible(False)
    for sp in ("left", "bottom"):
        ax.spines[sp].set_color(BORDER_COLOR)
        ax.spines[sp].set_linewidth(0.9)


def render_4panel_figure(
    data: Dict[str, Any],
    out_path: Path,
    figsize: Tuple[float, float],
    dpi: int,
    font_scale: float = 1.0,
    layout_mode: str = "docs",
    max_kb: int | None = None,
) -> Tuple[int, int, int]:
    """Render the 2x2 eBFE thread-scaling and peak-memory figure."""
    plt.rcParams.update(
        {
            "font.family": "DejaVu Sans",
            "axes.edgecolor": BORDER_COLOR,
            "figure.facecolor": BG_CARD,
        }
    )

    fig = plt.figure(figsize=figsize, dpi=dpi, facecolor=BG_CARD)

    # Layout tuning per aspect ratio so titles, legends, panels, and footers never crowd or clip.
    if layout_mode == "linkedin":
        top_margin, bottom_margin, hspace, wspace = 0.745, 0.135, 0.42, 0.21
        legend_y, legend_ncol = 0.875, 4
        title_y, sub_y = 0.968, 0.916
        left_margin = 0.068
    elif layout_mode == "x":
        top_margin, bottom_margin, hspace, wspace = 0.775, 0.125, 0.36, 0.20
        legend_y, legend_ncol = 0.880, 4
        title_y, sub_y = 0.962, 0.916
        left_margin = 0.062
    elif layout_mode == "square":
        top_margin, bottom_margin, hspace, wspace = 0.765, 0.125, 0.31, 0.25
        legend_y, legend_ncol = 0.885, 3
        title_y, sub_y = 0.962, 0.922
        left_margin = 0.082
    else:  # docs
        top_margin, bottom_margin, hspace, wspace = 0.800, 0.118, 0.34, 0.22
        legend_y, legend_ncol = 0.882, 4
        title_y, sub_y = 0.958, 0.914
        left_margin = 0.066

    gs = fig.add_gridspec(
        2,
        2,
        left=left_margin,
        right=0.978,
        top=top_margin,
        bottom=bottom_margin,
        hspace=hspace,
        wspace=wspace,
    )

    ax_time = fig.add_subplot(gs[0, 0])
    ax_spd = fig.add_subplot(gs[0, 1])
    ax_eff = fig.add_subplot(gs[1, 0])
    ax_mem = fig.add_subplot(gs[1, 1])

    # ---- Header ----
    fig.text(
        0.025,
        title_y,
        "fast-mesh 0.1.0 Thread Scaling & Peak Memory on Public eBFE Models",
        fontsize=14.6 * font_scale,
        fontweight="bold",
        color=NAVY,
        va="top",
    )
    fig.text(
        0.025,
        sub_y,
        "15/15 byte-identical vs HEC-RAS 7.0.1 across all 6 areas × 5 thread counts (n = 5 interleaved medians, quiet 8-core Windows host)",
        fontsize=9.4 * font_scale,
        color=SLATE_MID,
        va="top",
    )

    # ---- Shared Legend ----
    handles: List[mlines.Line2D] = []
    for st in CASE_STYLES:
        handles.append(
            mlines.Line2D(
                [],
                [],
                color=st["color"],
                marker=st["marker"],
                linewidth=st["lw"],
                markersize=st["ms"],
                label=st["label"],
            )
        )
    handles.append(
        mlines.Line2D(
            [],
            [],
            color=SLATE_MID,
            linestyle="--",
            linewidth=1.35,
            label="Dashed = HEC-RAS 7.0.1 (1w)",
        )
    )
    fig.legend(
        handles=handles,
        loc="upper center",
        bbox_to_anchor=(0.50, legend_y),
        ncol=legend_ncol,
        frameon=True,
        facecolor=BG_SUBTLE,
        edgecolor=BORDER_COLOR,
        fontsize=(7.8 if layout_mode == "square" else 8.2) * font_scale,
        handlelength=2.0,
        columnspacing=1.15,
        borderpad=0.42,
    )

    # =========================================================================
    # Panel A: Wall-clock time vs threads (log y) with HEC-RAS 7.0.1 baselines
    # =========================================================================
    style_axes(ax_time, font_scale)
    ax_time.set_yscale("log")
    ax_time.set_xlim(0.75, 9.75)
    ax_time.set_ylim(0.30, 380.0)
    ax_time.yaxis.set_major_formatter(mticker.FuncFormatter(lambda v, _: f"{v:g}"))
    ax_time.set_yticks([0.5, 1, 2, 5, 10, 20, 50, 100, 200])

    fm_time_labels: List[Tuple[float, str, str]] = []
    hec_time_labels: List[Tuple[float, str, str]] = []
    for st in CASE_STYLES:
        cid = st["id"]
        d = data[cid]
        ys = [d["fm_s"][t] for t in THREADS]
        ymins = [d["fm_min_s"][t] for t in THREADS]
        ymaxs = [d["fm_max_s"][t] for t in THREADS]
        ax_time.fill_between(THREADS, ymins, ymaxs, color=st["color"], alpha=0.14, zorder=st["zorder"] - 1)
        ax_time.plot(
            THREADS,
            ys,
            color=st["color"],
            marker=st["marker"],
            linewidth=st["lw"],
            markersize=st["ms"],
            zorder=st["zorder"],
        )
        ax_time.hlines(
            d["hec_s"],
            1.0,
            8.0,
            colors=st["color"],
            linestyles="--",
            linewidth=1.15,
            alpha=0.65,
            zorder=2,
        )
        t8 = d["fm_s"][8]
        t8_str = f"{t8:.2f}s" if t8 < 1.0 else f"{t8:.1f}s"
        fm_time_labels.append((t8, t8_str, st["color"]))
        hec_time_labels.append((d["hec_s"], f"{d['hec_s']:.0f}s", st["color"]))

    for yo, yp, txt, col in spread_labels_log(fm_time_labels, 0.145, 0.36, 11.5):
        ax_time.annotate(
            txt,
            xy=(8.08, yo),
            xytext=(8.28, yp),
            fontsize=7.6 * font_scale,
            fontweight="bold",
            color=col,
            va="center",
            arrowprops={"arrowstyle": "-", "color": col, "lw": 0.6, "alpha": 0.45}
            if abs(np.log10(yp) - np.log10(yo)) > 0.04
            else None,
        )
    for yo, yp, txt, col in spread_labels_log(hec_time_labels, 0.138, 12.5, 290.0):
        ax_time.annotate(
            txt,
            xy=(8.08, yo),
            xytext=(8.28, yp),
            fontsize=7.3 * font_scale,
            color=col,
            va="center",
            alpha=0.92,
            arrowprops={"arrowstyle": "-", "color": col, "lw": 0.55, "alpha": 0.4}
            if abs(np.log10(yp) - np.log10(yo)) > 0.04
            else None,
        )

    hec_min_s = min(data[st["id"]]["hec_s"] for st in CASE_STYLES)
    hec_max_s = max(data[st["id"]]["hec_s"] for st in CASE_STYLES)
    fm_min_s = min(data[st["id"]]["fm_s"][t] for st in CASE_STYLES for t in THREADS)
    fm_max_s = max(data[st["id"]]["fm_s"][t] for st in CASE_STYLES for t in THREADS)

    ax_time.text(
        1.05,
        265.0,
        f"HEC-RAS 7.0.1 baselines ({hec_min_s:.0f}–{hec_max_s:.0f} s)",
        fontsize=7.6 * font_scale,
        color=SLATE_MID,
        style="italic",
        va="center",
    )
    ax_time.text(
        1.05,
        0.37,
        f"fast-mesh 0.1.0 ({fm_min_s:.2f}–{fm_max_s:.1f} s)",
        fontsize=7.6 * font_scale,
        color=NAVY,
        fontweight="bold",
        va="center",
    )
    ax_time.set_title(
        "A. Wall-Clock Time vs Threads (log scale)",
        fontsize=10.4 * font_scale,
        fontweight="bold",
        color=NAVY,
        loc="left",
        pad=7,
    )
    ax_time.set_xlabel("FAST_MESH_THREADS", fontsize=8.6 * font_scale, color=SLATE_DARK)
    ax_time.set_ylabel("Wall-clock time (s)", fontsize=8.6 * font_scale, color=SLATE_DARK)

    # =========================================================================
    # Panel B: Speedup vs HEC-RAS 7.0.1
    # =========================================================================
    style_axes(ax_spd, font_scale)
    ax_spd.set_xlim(0.75, 9.75)
    ax_spd.set_ylim(0.0, 41.5)
    ax_spd.set_yticks([0, 5, 10, 15, 20, 25, 30, 35, 40])
    ax_spd.yaxis.set_major_formatter(mticker.FuncFormatter(lambda v, _: f"{int(v)}×"))

    spd_labels: List[Tuple[float, str, str]] = []
    for st in CASE_STYLES:
        cid = st["id"]
        d = data[cid]
        spds = [d["hec_s"] / d["fm_s"][t] for t in THREADS]
        ax_spd.plot(
            THREADS,
            spds,
            color=st["color"],
            marker=st["marker"],
            linewidth=st["lw"],
            markersize=st["ms"],
            zorder=st["zorder"],
        )
        spd_labels.append((spds[-1], f"{spds[-1]:.1f}×", st["color"]))

    for yo, yp, txt, col in spread_labels_linear(spd_labels, 2.5, 4.0, 39.5):
        ax_spd.annotate(
            txt,
            xy=(8.08, yo),
            xytext=(8.28, yp),
            fontsize=7.8 * font_scale,
            fontweight="bold",
            color=col,
            va="center",
            arrowprops={"arrowstyle": "-", "color": col, "lw": 0.6, "alpha": 0.45}
            if abs(yp - yo) > 0.6
            else None,
        )

    s1_vals = [data[st["id"]]["hec_s"] / data[st["id"]]["fm_s"][1] for st in CASE_STYLES]
    s4_vals = [data[st["id"]]["hec_s"] / data[st["id"]]["fm_s"][4] for st in CASE_STYLES]
    s8_vals = [data[st["id"]]["hec_s"] / data[st["id"]]["fm_s"][8] for st in CASE_STYLES]

    ax_spd.text(
        1.05,
        3.2,
        f"1T: {min(s1_vals):.1f}×–{max(s1_vals):.1f}×  |  4T: {min(s4_vals):.1f}×–{max(s4_vals):.1f}×  |  8T: {min(s8_vals):.1f}×–{max(s8_vals):.1f}×",
        fontsize=7.4 * font_scale,
        color=SLATE_MID,
        bbox={"boxstyle": "round,pad=0.3", "facecolor": BG_CARD, "edgecolor": BORDER_COLOR, "alpha": 0.92},
    )
    ax_spd.set_title(
        "B. Speedup vs HEC-RAS 7.0.1 Terrain-Less Compile",
        fontsize=10.4 * font_scale,
        fontweight="bold",
        color=NAVY,
        loc="left",
        pad=7,
    )
    ax_spd.set_xlabel("FAST_MESH_THREADS", fontsize=8.6 * font_scale, color=SLATE_DARK)
    ax_spd.set_ylabel("Speedup (T_HEC / T_fast-mesh)", fontsize=8.6 * font_scale, color=SLATE_DARK)

    # =========================================================================
    # Panel C: Parallel Efficiency T_1 / (p * T_p)
    # =========================================================================
    style_axes(ax_eff, font_scale)
    ax_eff.set_xlim(0.75, 10.25 if layout_mode == "square" else 9.95)
    ax_eff.set_ylim(0.0, 114.0)
    ax_eff.set_yticks([0, 20, 40, 60, 80, 100])
    ax_eff.yaxis.set_major_formatter(mticker.FuncFormatter(lambda v, _: f"{int(v)}%"))

    ax_eff.axhline(100.0, color=NAVY, linestyle="--", linewidth=1.25, alpha=0.65, zorder=2)
    ax_eff.text(
        8.05,
        103.5,
        "Ideal linear scaling (100%)",
        fontsize=7.5 * font_scale,
        color=NAVY,
        ha="right",
        va="bottom",
        style="italic",
    )

    eff_labels: List[Tuple[float, str, str]] = []
    for st in CASE_STYLES:
        cid = st["id"]
        d = data[cid]
        t1 = d["fm_s"][1]
        effs = [100.0 * t1 / (t * d["fm_s"][t]) for t in THREADS]
        s8 = t1 / d["fm_s"][8]
        ax_eff.plot(
            THREADS,
            effs,
            color=st["color"],
            marker=st["marker"],
            linewidth=st["lw"],
            markersize=st["ms"],
            zorder=st["zorder"],
        )
        eff_labels.append((effs[-1], f"{effs[-1]:.0f}% ({s8:.2f}×)", st["color"]))

    for yo, yp, txt, col in spread_labels_linear(eff_labels, 6.4, 6.0, 54.0):
        ax_eff.annotate(
            txt,
            xy=(8.08, yo),
            xytext=(8.24, yp),
            fontsize=7.1 * font_scale,
            fontweight="bold",
            color=col,
            va="center",
            arrowprops={"arrowstyle": "-", "color": col, "lw": 0.55, "alpha": 0.45}
            if abs(yp - yo) > 1.8
            else None,
        )

    c_d = data["cummins_g01"]
    c_s8 = c_d["fm_s"][1] / c_d["fm_s"][8]
    c_eff4 = 100.0 * c_d["fm_s"][1] / (4 * c_d["fm_s"][4])
    cap4_pcts = [100.0 * (data[st["id"]]["fm_s"][8] / data[st["id"]]["fm_s"][4]) for st in CASE_STYLES]

    ax_eff.text(
        4.10,
        75.5,
        "Measured 8T scaling vs 1T:\n"
        f"• 1.51M cells: {c_s8:.2f}× ({c_eff4:.0f}% eff. at 4T)\n"
        f"• 4T captures {min(cap4_pcts):.0f}–{max(cap4_pcts):.0f}% of 8T speed\n"
        "• Serial TIN & HDF I/O cap >4T gain",
        fontsize=7.3 * font_scale,
        color=SLATE_DARK,
        va="center",
        bbox={"boxstyle": "round,pad=0.35", "facecolor": BG_CARD, "edgecolor": BORDER_COLOR, "alpha": 0.94},
    )
    ax_eff.set_title(
        "C. Parallel Efficiency  T₁ / (p · Tₚ)  (8T vs 1T in parens)",
        fontsize=10.4 * font_scale,
        fontweight="bold",
        color=NAVY,
        loc="left",
        pad=7,
    )
    ax_eff.set_xlabel("FAST_MESH_THREADS (p)", fontsize=8.6 * font_scale, color=SLATE_DARK)
    ax_eff.set_ylabel("Parallel efficiency (%)", fontsize=8.6 * font_scale, color=SLATE_DARK)

    # =========================================================================
    # Panel D: Peak Memory (GiB) vs Threads with HEC-RAS 7.0.1 baselines
    # =========================================================================
    style_axes(ax_mem, font_scale)
    ax_mem.set_xlim(0.75, 10.05 if layout_mode == "square" else 9.85)
    max_mem_gib = max(
        max(data[st["id"]]["hec_gib"], max(data[st["id"]]["fm_gib"].values()))
        for st in CASE_STYLES
    )
    mem_ylim = max(2.28, max_mem_gib * 1.15)
    ax_mem.set_ylim(0.0, mem_ylim)
    if mem_ylim <= 2.35:
        ax_mem.set_yticks([0.0, 0.5, 1.0, 1.5, 2.0])
    else:
        ax_mem.yaxis.set_major_locator(mticker.MaxNLocator(nbins=5))
    ax_mem.yaxis.set_major_formatter(mticker.FuncFormatter(lambda v, _: f"{v:.1f}"))

    for st in CASE_STYLES:
        cid = st["id"]
        d = data[cid]
        mems = [d["fm_gib"][t] for t in THREADS]
        ax_mem.plot(
            THREADS,
            mems,
            color=st["color"],
            marker=st["marker"],
            linewidth=st["lw"],
            markersize=st["ms"],
            zorder=st["zorder"],
        )
        ax_mem.hlines(
            d["hec_gib"],
            1.0,
            8.0,
            colors=st["color"],
            linestyles="--",
            linewidth=1.15,
            alpha=0.65,
            zorder=2,
        )

    combined_mem: List[Tuple[float, str, str]] = []
    for st in CASE_STYLES:
        d = data[st["id"]]
        combined_mem.append((d["hec_gib"], f"HEC {d['hec_gib']:.2f}", st["color"]))
        combined_mem.append((d["fm_gib"][8], f"{d['fm_gib'][8]:.2f} GiB", st["color"]))

    mem_gap = 0.158 * (mem_ylim / 2.28)
    for yo, yp, txt, col in spread_labels_linear(
        combined_mem, mem_gap, 0.035 * mem_ylim, 0.947 * mem_ylim
    ):
        is_hec = txt.startswith("HEC")
        ax_mem.annotate(
            txt,
            xy=(8.08, yo),
            xytext=(8.24, yp),
            fontsize=(6.9 if is_hec else 7.3) * font_scale,
            fontweight="normal" if is_hec else "bold",
            color=col,
            alpha=0.88 if is_hec else 1.0,
            va="center",
            arrowprops={"arrowstyle": "-", "color": col, "lw": 0.55, "alpha": 0.42}
            if abs(yp - yo) > 0.015 * mem_ylim
            else None,
        )

    n_lower_ram = sum(1 for st in CASE_STYLES if data[st["id"]]["fm_gib"][8] < data[st["id"]]["hec_gib"])
    c_fm8_gib = data["cummins_g01"]["fm_gib"][8]
    c_hec_gib = data["cummins_g01"]["hec_gib"]

    ax_mem.text(
        1.05,
        0.781 * mem_ylim,
        f"Lower RAM than HEC-RAS on {n_lower_ram} of {len(CASE_STYLES)} areas\n"
        f"(1.51M: {c_fm8_gib:.2f} vs {c_hec_gib:.2f} GiB; flat 2T→8T)",
        fontsize=7.3 * font_scale,
        color=SLATE_DARK,
        va="center",
        bbox={"boxstyle": "round,pad=0.35", "facecolor": BG_CARD, "edgecolor": BORDER_COLOR, "alpha": 0.94},
    )
    ax_mem.set_title(
        "D. Peak Memory (GiB) vs Threads (dashed = HEC-RAS 7.0.1)",
        fontsize=10.4 * font_scale,
        fontweight="bold",
        color=NAVY,
        loc="left",
        pad=7,
    )
    ax_mem.set_xlabel("FAST_MESH_THREADS", fontsize=8.6 * font_scale, color=SLATE_DARK)
    ax_mem.set_ylabel("Peak working set (GiB)", fontsize=8.6 * font_scale, color=SLATE_DARK)

    # ---- Footer / Caveat (explicitly wrapped per aspect ratio so nothing clips) ----
    if layout_mode == "square":
        footer = (
            "Measured medians (n = 5 interleaved runs, warm-up discarded) on quiet 8-core Xeon W-1370P Windows 11 host; 15/15 byte-identical across 1–8 threads.\n"
            "*Areas C & D have internal SA/2D bridge connections and use --source-hdf for 15/15 equivalence. HEC-RAS 7.0.1 runs terrain-less preprocessing via\n"
            "RAS Commander (1w; 8w/default within 2–4%) and also performs geometry work (startup, connections, boundary lines, property-table checks) fast-mesh\n"
            "does not. Memory = Windows kernel PeakWorkingSetSize (fast-mesh) / Ras.exe process-tree peak (HEC-RAS); 1 GiB = 1,024 MiB."
        )
        foot_fs = 6.9 * font_scale
    elif layout_mode in ("linkedin", "x"):
        footer = (
            "*Areas C & D have internal SA/2D bridge connections and use --source-hdf for 15/15 equivalence. HEC-RAS 7.0.1 runs terrain-less preprocessing via RAS Commander (1w; 8w/default within 2–4%)\n"
            "and also performs geometry work (process startup, connections, boundary lines, property-table checks) that fast-mesh does not. "
            "Memory = kernel PeakWorkingSetSize (fast-mesh) / Ras.exe tree peak (HEC-RAS); 1 GiB = 1,024 MiB."
        )
        foot_fs = 6.9 * font_scale
    else:
        footer = (
            "Measured medians (n = 5 interleaved runs, warm-up discarded) on quiet 8-core Xeon W-1370P Windows 11 host; "
            "15/15 byte-identical & cross-thread deterministic across 1–8 threads.\n"
            "*Areas C & D include internal SA/2D bridge connections and use --source-hdf for 15/15 equivalence. "
            "HEC-RAS 7.0.1 runs terrain-less preprocessing via RAS Commander (native_worker_threads=1; 8w/default within 2–4%);\n"
            "HEC-RAS also performs geometry work (process startup, connections, boundary lines, property-table checks) that fast-mesh does not. "
            "Memory = kernel PeakWorkingSetSize (fast-mesh) / Ras.exe tree peak (HEC-RAS), 1 GiB = 1,024 MiB."
        )
        foot_fs = 7.3 * font_scale

    fig.text(
        0.025,
        0.014,
        footer,
        fontsize=foot_fs,
        color=SLATE_MUTED,
        va="bottom",
        ha="left",
        linespacing=1.35,
    )

    out_path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_path, dpi=dpi, facecolor=BG_CARD)
    plt.close(fig)

    # Optimize PNG size (and quantize gently if needed to stay strictly under max_kb)
    img = Image.open(out_path)
    w, h = img.size
    img.save(out_path, format="PNG", optimize=True, compress_level=9)
    size_bytes = out_path.stat().st_size
    if max_kb is not None and size_bytes > max_kb * 1024:
        q = img.convert("RGB").quantize(colors=256, method=Image.Quantize.MEDIANCUT, dither=Image.Dither.NONE)
        q.save(out_path, format="PNG", optimize=True, compress_level=9)
        size_bytes = out_path.stat().st_size
    return w, h, size_bytes


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--summary-json",
        type=Path,
        default=None,
        help="Optional path to benchmark summary.json (defaults to embedded verified CLB-04 dataset).",
    )
    parser.add_argument(
        "--docs-out",
        type=Path,
        default=Path("docs/assets/fast-mesh/fast-mesh-ebfe-thread-scaling.png"),
        help="Output path for the committed MkDocs figure (< 500 KB).",
    )
    parser.add_argument(
        "--social-dir",
        type=Path,
        default=None,
        help="Optional external directory for social PNG exports (1200x627, 1600x900, 1080x1080).",
    )
    args = parser.parse_args(argv)

    data = load_summary(args.summary_json)

    # 1. Docs figure (< 500 KB)
    w, h, nbytes = render_4panel_figure(
        data,
        args.docs_out,
        figsize=(14.0, 9.6),
        dpi=140,
        font_scale=1.0,
        layout_mode="docs",
        max_kb=490,
    )
    print(f"Docs figure: {args.docs_out} ({w}x{h}, {nbytes / 1024:.1f} KB)")

    # 2. Optional social exports (exact pixel sizes)
    if args.social_dir is not None:
        args.social_dir.mkdir(parents=True, exist_ok=True)
        specs = [
            ("fast-mesh-ebfe-scaling-1200x627-linkedin.png", (12.0, 6.27), 100, 0.78, "linkedin"),
            ("fast-mesh-ebfe-scaling-1600x900-x.png", (16.0, 9.0), 100, 0.98, "x"),
            ("fast-mesh-ebfe-scaling-1080x1080-square.png", (10.8, 10.8), 100, 0.86, "square"),
        ]
        for fname, fsize, sdpi, fscale, lmode in specs:
            p = args.social_dir / fname
            sw, sh, sb = render_4panel_figure(
                data, p, figsize=fsize, dpi=sdpi, font_scale=fscale, layout_mode=lmode, max_kb=None
            )
            print(f"Social PNG : {p} ({sw}x{sh}, {sb / 1024:.1f} KB)")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
