"""Generate the TauDEM-fast 0.1.1 thread-scaling, peak-memory, and per-step figures.

Renders:
1. Main 4-panel documentation chart (< 500 KB):
   A. Wall-clock time vs threads (log scale) with C++ TauDEM 5.3.7 baselines
   B. Speedup vs C++ TauDEM 5.3.7 (4 MPI ranks, log scale)
   C. Parallel efficiency T_1 / (p * T_p) vs ideal 100% line
   D. Peak working set (GiB, log scale) vs threads with C++ TauDEM 5.3.7 baselines
2. Per-step 2-panel documentation chart (< 350 KB):
   A. C++ D8FlowDir flat-resolution dominance vs balanced taudem-fast stage times
   B. Per-step parallel scaling & efficiency across all 7 ported tools (83.2M terrain)
3. Social-media PNG exports (1200x627 LinkedIn, 1600x900 X, 1080x1080 square)
   outside the repository.

All values are measured medians (n = 5 interleaved rounds after 1 discarded warm-up
round for taudem-fast 0.1.1; C++ TauDEM 5.3.7 + MS-MPI on the same host) recorded
on 2026-12-04 on quiet Windows 11 host CLB-04 (Intel Xeon W-1370P, 8C/8T @ 3.60 GHz,
24 GiB RAM, B: virtio-SCSI NVMe).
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

DATASET_STYLES: List[Dict[str, Any]] = [
    {
        "id": "logan",
        "label": "Logan, UT (1.6M)",
        "short": "Logan",
        "color": "#475569",
        "marker": "o",
        "lw": 1.9,
        "ms": 5.5,
        "zorder": 3,
    },
    {
        "id": "muncie",
        "label": "Muncie, IN (35.8M, 73% flat)",
        "short": "Muncie",
        "color": "#D97706",
        "marker": "D",
        "lw": 2.1,
        "ms": 5.4,
        "zorder": 5,
    },
    {
        "id": "spring_creek",
        "label": "Spring Creek, IL (55.5M)",
        "short": "Spring Crk",
        "color": "#0B93C7",
        "marker": "s",
        "lw": 2.1,
        "ms": 5.5,
        "zorder": 4,
    },
    {
        "id": "ras70_mosaic",
        "label": "HEC-RAS 7.0 mosaic (83.2M)",
        "short": "RAS70",
        "color": "#1E8E62",
        "marker": "^",
        "lw": 2.2,
        "ms": 6.2,
        "zorder": 6,
    },
    {
        "id": "lake_maurepas",
        "label": "Lake Maurepas, LA (608M)",
        "short": "Maurepas",
        "color": "#C84B14",
        "marker": "o",
        "lw": 2.7,
        "ms": 6.5,
        "zorder": 8,
    },
]

# Embedded verified dataset from CLB-04 quiet-host benchmark (2026-12-04).
# Units: wall time in seconds; peak memory in GiB (1 GiB = 1,024 MiB = 2^30 bytes).
MEASURED_CLB04_20261204: Dict[str, Any] = {
    "datasets": {
        "logan": {
            "cells": 1635100,
            "flat_pct": 1.3,
            "cpp_4r_s": 1.044,
            "cpp_4r_gib": 0.128,
            "cpp_ranks_s": {1: 1.611, 2: 1.180, 4: 1.044, 6: 1.042, 8: 1.174},
            "cpp_ranks_gib": {1: 0.067, 2: 0.089, 4: 0.128, 6: 0.167, 8: 0.206},
            "cpp_timed_out": False,
            "rs_s": {1: 0.397, 2: 0.286, 4: 0.243, 6: 0.241, 8: 0.248},
            "rs_min_s": {1: 0.388, 2: 0.280, 4: 0.241, 6: 0.237, 8: 0.245},
            "rs_max_s": {1: 0.415, 2: 0.294, 4: 0.264, 6: 0.254, 8: 0.264},
            "rs_gib": {1: 0.0300, 2: 0.0310, 4: 0.0320, 6: 0.0329, 8: 0.0332},
        },
        "muncie": {
            "cells": 35813896,
            "flat_pct": 73.0,
            "cpp_4r_s": 1781.885,
            "cpp_4r_gib": 1.507,
            "cpp_ranks_s": {4: 1781.885},
            "cpp_ranks_gib": {4: 1.507},
            "cpp_timed_out": False,
            "rs_s": {1: 8.504, 2: 4.699, 4: 2.761, 6: 2.187, 8: 1.973},
            "rs_min_s": {1: 8.463, 2: 4.651, 4: 2.733, 6: 2.150, 8: 1.930},
            "rs_max_s": {1: 8.636, 2: 4.783, 4: 2.811, 6: 2.257, 8: 2.049},
            "rs_gib": {1: 0.3607, 2: 0.3612, 4: 0.3651, 6: 0.3672, 8: 0.3690},
        },
        "spring_creek": {
            "cells": 55537740,
            "flat_pct": 12.7,
            "cpp_4r_s": 248.737,
            "cpp_4r_gib": 1.764,
            "cpp_ranks_s": {1: 713.783, 2: 374.389, 4: 248.737, 6: 181.422, 8: 147.390},
            "cpp_ranks_gib": {1: 1.462, 2: 1.584, 4: 1.764, 6: 1.897, 8: 1.979},
            "cpp_timed_out": False,
            "rs_s": {1: 10.063, 2: 5.417, 4: 3.125, 6: 2.423, 8: 2.213},
            "rs_min_s": {1: 10.015, 2: 5.399, 4: 3.097, 6: 2.388, 8: 2.164},
            "rs_max_s": {1: 10.280, 2: 5.512, 4: 3.214, 6: 2.473, 8: 2.465},
            "rs_gib": {1: 0.4840, 2: 0.4852, 4: 0.4875, 6: 0.4892, 8: 0.4903},
        },
        "ras70_mosaic": {
            "cells": 83247540,
            "flat_pct": 16.8,
            "cpp_4r_s": 908.302,
            "cpp_4r_gib": 3.315,
            "cpp_ranks_s": {4: 908.302},
            "cpp_ranks_gib": {4: 3.315},
            "cpp_timed_out": False,
            "rs_s": {1: 20.711, 2: 9.682, 4: 5.432, 6: 4.183, 8: 3.694},
            "rs_min_s": {1: 20.468, 2: 9.603, 4: 5.395, 6: 4.101, 8: 3.591},
            "rs_max_s": {1: 20.922, 2: 9.811, 4: 5.704, 6: 4.329, 8: 3.854},
            "rs_gib": {1: 0.7420, 2: 0.7430, 4: 0.7443, 6: 0.7481, 8: 0.7528},
        },
        "lake_maurepas": {
            "cells": 608148441,
            "flat_pct": 48.4,
            "cpp_4r_s": 1630.093,  # pitremove 430.065s + d8flowdir 1200.028s timeout cap (lower bound)
            "cpp_4r_gib": 19.610,
            "cpp_ranks_s": {4: 1630.093},
            "cpp_ranks_gib": {4: 19.610},
            "cpp_timed_out": True,
            "rs_s": {1: 129.758, 2: 65.109, 4: 37.253, 6: 28.086, 8: 24.940},
            "rs_min_s": {1: 128.385, 2: 64.084, 4: 35.128, 6: 27.611, 8: 24.477},
            "rs_max_s": {1: 130.710, 2: 66.224, 4: 38.012, 6: 29.713, 8: 27.209},
            "rs_gib": {1: 5.1674, 2: 5.1704, 4: 5.1746, 6: 5.1778, 8: 5.1799},
        },
    },
    "per_step_ras70": {
        "pitremove": {1: 8.478, 2: 3.058, 4: 1.696, 6: 1.313, 8: 1.167},
        "d8flowdir": {1: 8.505, 2: 4.666, 4: 2.676, 6: 2.110, 8: 1.856},
        "aread8": {1: 4.567, 2: 2.549, 4: 1.480, 6: 1.142, 8: 0.999},
        "threshold": {1: 1.020, 2: 0.582, 4: 0.375, 6: 0.326, 8: 0.301},
        "streamnet": {1: 3.977, 2: 3.042, 4: 2.634, 6: 2.541, 8: 2.500},
        "dinfflowdir": {1: 19.838, 2: 12.922, 4: 9.113, 6: 7.915, 8: 7.479},
        "areadinf": {1: 12.242, 2: 9.865, 4: 8.649, 6: 8.265, 8: 8.145},
    },
    "stage_share_chain3": {
        "muncie": {
            "cpp": {"pitremove": 3.761, "d8flowdir": 1774.846, "aread8": 3.277},
            "rs6": {"pitremove": 0.455, "d8flowdir": 1.376, "aread8": 0.553},
        },
        "spring_creek": {
            "cpp": {"pitremove": 21.319, "d8flowdir": 223.313, "aread8": 4.119},
            "rs6": {"pitremove": 1.020, "d8flowdir": 1.077, "aread8": 0.632},
        },
        "ras70_mosaic": {
            "cpp": {"pitremove": 36.912, "d8flowdir": 864.701, "aread8": 6.690},
            "rs6": {"pitremove": 1.313, "d8flowdir": 2.110, "aread8": 1.142},
        },
        "lake_maurepas": {
            "cpp": {"pitremove": 430.065, "d8flowdir": 1200.028, "aread8": 0.0, "d8_capped": True},
            "rs6": {"pitremove": 6.859, "d8flowdir": 16.534, "aread8": 6.631},
        },
    },
}


def load_summary(summary_path: Path | None) -> Dict[str, Any]:
    """Load dataset from a raw benchmark summary.json or return embedded data."""
    if summary_path is None:
        return {**MEASURED_CLB04_20261204, "is_embedded": True}
    raw = json.loads(summary_path.read_text(encoding="utf-8"))
    by = {(r["dataset"], r["impl"], r["mode"], r["step"], int(r["workers"])): r for r in raw["summary"]}
    timeouts = {
        (t["dataset"], t["impl"], t["mode"], t["step"], int(t["workers"])): t
        for t in raw.get("timeouts", [])
    }

    out_ds: Dict[str, Any] = {}
    for st in DATASET_STYLES:
        did = st["id"]
        base = MEASURED_CLB04_20261204["datasets"][did]
        rs_s, rs_min, rs_max, rs_gib = {}, {}, {}, {}
        for t in THREADS:
            r = by[(did, "taudem-fast", "fused", "pipeline", t)]
            rs_s[t] = float(r["median_s"])
            rs_min[t] = float(r["min_s"])
            rs_max[t] = float(r["max_s"])
            rs_gib[t] = float(r["median_peak_gib"])
        cpp_ranks_s, cpp_ranks_gib = {}, {}
        for rnk in THREADS:
            rc = by.get((did, "taudem-cpp-5.3.7", "separate", "chain3_total", rnk))
            if rc:
                cpp_ranks_s[rnk] = float(rc["median_s"])
                cpp_ranks_gib[rnk] = float(rc["median_peak_gib"])
        cpp_d8_to = timeouts.get((did, "taudem-cpp-5.3.7", "separate", "d8flowdir", 4))
        timed_out = (4 not in cpp_ranks_s) and (cpp_d8_to is not None)
        if timed_out:
            pit = by[(did, "taudem-cpp-5.3.7", "separate", "pitremove", 4)]
            cpp_4r_s = float(pit["median_s"]) + float(cpp_d8_to["wall_s"])
            cpp_4r_gib = max(float(pit["median_peak_gib"]), float(cpp_d8_to["peak_wset_gib"]))
            cpp_ranks_s[4] = cpp_4r_s
            cpp_ranks_gib[4] = cpp_4r_gib
        else:
            cpp_4r_s = cpp_ranks_s[4]
            cpp_4r_gib = cpp_ranks_gib[4]
        out_ds[did] = {
            "cells": int(raw["meta"]["dems"][did]["cells"]),
            "flat_pct": base["flat_pct"],
            "cpp_4r_s": cpp_4r_s,
            "cpp_4r_gib": cpp_4r_gib,
            "cpp_ranks_s": cpp_ranks_s,
            "cpp_ranks_gib": cpp_ranks_gib,
            "cpp_timed_out": timed_out,
            "cpp_d8_cap_s": float(cpp_d8_to["wall_s"]) if timed_out and cpp_d8_to else None,
            "rs_s": rs_s,
            "rs_min_s": rs_min,
            "rs_max_s": rs_max,
            "rs_gib": rs_gib,
        }

    per_step_ras70: Dict[str, Dict[int, float]] = {}
    for step in ("pitremove", "d8flowdir", "aread8", "threshold", "streamnet", "dinfflowdir", "areadinf"):
        per_step_ras70[step] = {
            t: float(by[("ras70_mosaic", "taudem-fast", "separate", step, t)]["median_s"]) for t in THREADS
        }

    stage_share: Dict[str, Any] = {}
    for did in ("muncie", "spring_creek", "ras70_mosaic", "lake_maurepas"):
        cpp_d8_to = timeouts.get((did, "taudem-cpp-5.3.7", "separate", "d8flowdir", 4))
        has_completed_d8 = (did, "taudem-cpp-5.3.7", "separate", "d8flowdir", 4) in by
        d8_capped = (not has_completed_d8) and (cpp_d8_to is not None)
        cpp_d: Dict[str, Any] = {
            "pitremove": float(by[(did, "taudem-cpp-5.3.7", "separate", "pitremove", 4)]["median_s"]),
            "d8flowdir": float(cpp_d8_to["wall_s"])
            if d8_capped and cpp_d8_to is not None
            else float(by[(did, "taudem-cpp-5.3.7", "separate", "d8flowdir", 4)]["median_s"]),
            "aread8": 0.0
            if d8_capped
            else float(by[(did, "taudem-cpp-5.3.7", "separate", "aread8", 4)]["median_s"]),
        }
        if d8_capped:
            cpp_d["d8_capped"] = True
        rs6_d = {
            st: float(by[(did, "taudem-fast", "separate", st, 6)]["median_s"])
            for st in ("pitremove", "d8flowdir", "aread8")
        }
        stage_share[did] = {"cpp": cpp_d, "rs6": rs6_d}

    return {
        "datasets": out_ds,
        "per_step_ras70": per_step_ras70,
        "stage_share_chain3": stage_share,
        "is_embedded": False,
    }


def spread_labels_linear(
    items: List[Tuple[float, str, str]],
    min_gap: float,
    y_min: float,
    y_max: float,
) -> List[Tuple[float, float, str, str]]:
    ordered = sorted(items, key=lambda x: x[0])
    ys = [x[0] for x in ordered]
    for i in range(1, len(ys)):
        if ys[i] - ys[i - 1] < min_gap:
            ys[i] = ys[i - 1] + min_gap
    if ys and ys[-1] > y_max:
        shift = ys[-1] - y_max
        ys = [y - shift for y in ys]
        for i in range(len(ys) - 2, -1, -1):
            if ys[i + 1] - ys[i] < min_gap:
                ys[i] = ys[i + 1] - min_gap
    if ys and ys[0] < y_min:
        shift = y_min - ys[0]
        ys = [y + shift for y in ys]
        for i in range(1, len(ys)):
            if ys[i] - ys[i - 1] < min_gap:
                ys[i] = ys[i - 1] + min_gap
    return [(ordered[i][0], ys[i], ordered[i][1], ordered[i][2]) for i in range(len(ordered))]


def spread_labels_log(
    items: List[Tuple[float, str, str]],
    min_log_gap: float,
    y_min: float,
    y_max: float,
) -> List[Tuple[float, float, str, str]]:
    log_items = [(float(np.log10(y)), txt, col) for y, txt, col in items]
    placed = spread_labels_linear(log_items, min_log_gap, float(np.log10(y_min)), float(np.log10(y_max)))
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


def save_optimized_png(fig: plt.Figure, out_path: Path, dpi: int, max_kb: int | None = None) -> Tuple[int, int, int]:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_path, dpi=dpi, facecolor=BG_CARD)
    plt.close(fig)
    img = Image.open(out_path)
    w, h = img.size
    img.save(out_path, format="PNG", optimize=True, compress_level=9)
    size_bytes = out_path.stat().st_size
    if max_kb is not None and size_bytes > max_kb * 1024:
        q = img.convert("RGB").quantize(colors=256, method=Image.Quantize.MEDIANCUT, dither=Image.Dither.NONE)
        q.save(out_path, format="PNG", optimize=True, compress_level=9)
        size_bytes = out_path.stat().st_size
    return w, h, size_bytes


def render_4panel_figure(
    bundle: Dict[str, Any],
    out_path: Path,
    figsize: Tuple[float, float],
    dpi: int,
    font_scale: float = 1.0,
    layout_mode: str = "docs",
    max_kb: int | None = None,
) -> Tuple[int, int, int]:
    """Render the 2x2 TauDEM-fast thread-scaling and peak-memory figure."""
    data = bundle["datasets"]
    plt.rcParams.update(
        {
            "font.family": "DejaVu Sans",
            "axes.edgecolor": BORDER_COLOR,
            "figure.facecolor": BG_CARD,
        }
    )

    fig = plt.figure(figsize=figsize, dpi=dpi, facecolor=BG_CARD)

    if layout_mode == "linkedin":
        top_margin, bottom_margin, hspace, wspace = 0.745, 0.135, 0.43, 0.21
        legend_y, legend_ncol = 0.875, 3
        title_y, sub_y = 0.968, 0.916
        left_margin = 0.068
    elif layout_mode == "x":
        top_margin, bottom_margin, hspace, wspace = 0.770, 0.125, 0.37, 0.20
        legend_y, legend_ncol = 0.878, 3
        title_y, sub_y = 0.962, 0.916
        left_margin = 0.062
    elif layout_mode == "square":
        top_margin, bottom_margin, hspace, wspace = 0.765, 0.128, 0.32, 0.25
        legend_y, legend_ncol = 0.885, 3
        title_y, sub_y = 0.962, 0.922
        left_margin = 0.082
    else:  # docs
        top_margin, bottom_margin, hspace, wspace = 0.795, 0.118, 0.35, 0.22
        legend_y, legend_ncol = 0.882, 3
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
        "TauDEM-fast 0.1.1 Thread Scaling & Peak Memory on Public DEMs",
        fontsize=14.4 * font_scale,
        fontweight="bold",
        color=NAVY,
        va="top",
    )
    fig.text(
        0.025,
        sub_y,
        "PitRemove → D8FlowDir → AreaD8 (fused pipeline) vs C++ TauDEM 5.3.7 (n = 5 interleaved medians, quiet 8-core Windows host)",
        fontsize=9.2 * font_scale,
        color=SLATE_MID,
        va="top",
    )

    # ---- Shared Legend ----
    handles: List[mlines.Line2D] = []
    for st in DATASET_STYLES:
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
            label="Dashed = C++ TauDEM 5.3.7 (MPI)",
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
        fontsize=(7.6 if layout_mode == "square" else 8.1) * font_scale,
        handlelength=2.0,
        columnspacing=1.15,
        borderpad=0.42,
    )

    # =========================================================================
    # Panel A: Wall-clock time vs threads (log y) with C++ TauDEM baselines
    # =========================================================================
    style_axes(ax_time, font_scale)
    ax_time.set_yscale("log")
    ax_time.set_xlim(0.75, 10.15 if layout_mode == "square" else 9.95)
    ax_time.set_ylim(0.15, 4200.0)
    ax_time.yaxis.set_major_formatter(mticker.FuncFormatter(lambda v, _: f"{v:g}"))
    ax_time.set_yticks([0.2, 0.5, 1, 2, 5, 10, 20, 50, 100, 200, 500, 1000, 2000])

    rs_time_labels: List[Tuple[float, str, str]] = []
    cpp_time_labels: List[Tuple[float, str, str]] = []
    for st in DATASET_STYLES:
        did = st["id"]
        d = data[did]
        ys = [d["rs_s"][t] for t in THREADS]
        ymins = [d["rs_min_s"][t] for t in THREADS]
        ymaxs = [d["rs_max_s"][t] for t in THREADS]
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
        # C++ baseline: plot rank curve when measured across all ranks, else 4-rank horizontal line
        if len(d["cpp_ranks_s"]) > 1:
            rk_x = sorted(d["cpp_ranks_s"].keys())
            rk_y = [d["cpp_ranks_s"][r] for r in rk_x]
            ax_time.plot(
                rk_x,
                rk_y,
                color=st["color"],
                linestyle="--",
                marker=st["marker"],
                markersize=st["ms"] * 0.65,
                markerfacecolor="white",
                linewidth=1.25,
                alpha=0.78,
                zorder=2,
            )
            cpp_end_y = rk_y[-1]
            cpp_lbl = f"{cpp_end_y:.2f}s" if cpp_end_y < 10 else f"{cpp_end_y:.0f}s"
        else:
            cpp_end_y = d["cpp_4r_s"]
            ax_time.hlines(
                cpp_end_y,
                1.0,
                8.0,
                colors=st["color"],
                linestyles="--",
                linewidth=1.2,
                alpha=0.68,
                zorder=2,
            )
            cpp_lbl = f">{cpp_end_y:.0f}s*" if d["cpp_timed_out"] else f"{cpp_end_y:.0f}s"
        cpp_time_labels.append((cpp_end_y, cpp_lbl, st["color"]))

        t8 = d["rs_s"][8]
        t8_str = f"{t8:.2f}s" if t8 < 1.0 else f"{t8:.1f}s"
        rs_time_labels.append((t8, t8_str, st["color"]))

    all_time_labels = [(y, txt, col, True) for y, txt, col in rs_time_labels] + [
        (y, txt, col, False) for y, txt, col in cpp_time_labels
    ]
    # Spread separately for clarity on log scale
    for yo, yp, txt, col in spread_labels_log(rs_time_labels, 0.24, 0.20, 45.0):
        ax_time.annotate(
            txt,
            xy=(8.08, yo),
            xytext=(8.26, yp),
            fontsize=7.5 * font_scale,
            fontweight="bold",
            color=col,
            va="center",
            arrowprops={"arrowstyle": "-", "color": col, "lw": 0.55, "alpha": 0.45}
            if abs(np.log10(yp) - np.log10(yo)) > 0.05
            else None,
        )
    for yo, yp, txt, col in spread_labels_log(cpp_time_labels, 0.24, 0.70, 3200.0):
        ax_time.annotate(
            txt,
            xy=(8.08, yo),
            xytext=(8.26, yp),
            fontsize=7.1 * font_scale,
            color=col,
            va="center",
            alpha=0.90,
            arrowprops={"arrowstyle": "-", "color": col, "lw": 0.50, "alpha": 0.38}
            if abs(np.log10(yp) - np.log10(yo)) > 0.05
            else None,
        )

    completed_cpp_s = [data[st["id"]]["cpp_4r_s"] for st in DATASET_STYLES if not data[st["id"]]["cpp_timed_out"]]
    lm_d = data["lake_maurepas"]
    cpp_note = (
        f"C++ TauDEM 5.3.7 ({min(completed_cpp_s):.1f} s – {max(completed_cpp_s):,.0f} s"
        + (f"; Maurepas >{lm_d['cpp_4r_s']:,.0f} s cap*)" if lm_d["cpp_timed_out"] else ")")
    )
    ax_time.text(
        1.05,
        2900.0,
        cpp_note,
        fontsize=7.2 * font_scale,
        color=SLATE_MID,
        style="italic",
        va="center",
    )
    ax_time.set_title(
        "A. Wall-Clock Time vs Threads / MPI Ranks (log scale)",
        fontsize=10.2 * font_scale,
        fontweight="bold",
        color=NAVY,
        loc="left",
        pad=7,
    )
    ax_time.set_xlabel("RAYON_NUM_THREADS / MPI ranks", fontsize=8.5 * font_scale, color=SLATE_DARK)
    ax_time.set_ylabel("Wall-clock time (s)", fontsize=8.5 * font_scale, color=SLATE_DARK)

    # =========================================================================
    # Panel B: Speedup vs C++ TauDEM 5.3.7 (4 MPI ranks, log scale)
    # =========================================================================
    style_axes(ax_spd, font_scale)
    ax_spd.set_yscale("log")
    ax_spd.set_xlim(0.75, 10.15 if layout_mode == "square" else 9.95)
    ax_spd.set_ylim(1.5, 1800.0)
    ax_spd.set_yticks([2, 5, 10, 20, 50, 100, 200, 500, 1000])
    ax_spd.yaxis.set_major_formatter(mticker.FuncFormatter(lambda v, _: f"{int(v)}×"))

    spd_labels: List[Tuple[float, str, str]] = []
    for st in DATASET_STYLES:
        did = st["id"]
        d = data[did]
        spds = [d["cpp_4r_s"] / d["rs_s"][t] for t in THREADS]
        ls = ":" if d["cpp_timed_out"] else "-"
        ax_spd.plot(
            THREADS,
            spds,
            color=st["color"],
            marker=st["marker"],
            linestyle=ls,
            linewidth=st["lw"],
            markersize=st["ms"],
            zorder=st["zorder"],
        )
        lbl = f">{spds[-1]:.0f}×*" if d["cpp_timed_out"] else (f"{spds[-1]:.1f}×" if spds[-1] < 10 else f"{spds[-1]:.0f}×")
        spd_labels.append((spds[-1], lbl, st["color"]))

    for yo, yp, txt, col in spread_labels_log(spd_labels, 0.24, 2.5, 1400.0):
        ax_spd.annotate(
            txt,
            xy=(8.08, yo),
            xytext=(8.26, yp),
            fontsize=7.7 * font_scale,
            fontweight="bold",
            color=col,
            va="center",
            arrowprops={"arrowstyle": "-", "color": col, "lw": 0.55, "alpha": 0.45}
            if abs(np.log10(yp) - np.log10(yo)) > 0.05
            else None,
        )

    completed_lidar = [k for k in ("muncie", "spring_creek", "ras70_mosaic") if not data[k]["cpp_timed_out"]]
    lidar_s8 = [data[k]["cpp_4r_s"] / data[k]["rs_s"][8] for k in completed_lidar]
    lm_s8 = data["lake_maurepas"]["cpp_4r_s"] / data["lake_maurepas"]["rs_s"][8]
    lm_line = (
        f"*Maurepas (608M): >{lm_s8:.0f}× vs cap (>{10800.0 / data['lake_maurepas']['rs_s'][8]:.0f}× vs 3h Linux)"
        if data["lake_maurepas"]["cpp_timed_out"]
        else f"Maurepas (608M): {lm_s8:.0f}× vs C++ 4r"
    )
    ax_spd.text(
        3.55,
        10.2,
        f"36M–83M LiDAR at 8T: {min(lidar_s8):.0f}×–{max(lidar_s8):.0f}× vs C++ 4r\n{lm_line}",
        fontsize=6.9 * font_scale,
        color=SLATE_DARK,
        va="center",
        bbox={"boxstyle": "round,pad=0.28", "facecolor": BG_CARD, "edgecolor": BORDER_COLOR, "alpha": 0.94},
    )
    ax_spd.set_title(
        "B. Speedup vs C++ 5.3.7 (4 MPI ranks, log)" if layout_mode == "square" else "B. Speedup vs C++ TauDEM 5.3.7 (4 MPI ranks, log)",
        fontsize=(9.6 if layout_mode == "square" else 10.1) * font_scale,
        fontweight="bold",
        color=NAVY,
        loc="left",
        pad=7,
    )
    ax_spd.set_xlabel("RAYON_NUM_THREADS", fontsize=8.5 * font_scale, color=SLATE_DARK)
    ax_spd.set_ylabel("Speedup (T_C++4r / T_taudem-fast)", fontsize=8.5 * font_scale, color=SLATE_DARK)

    # =========================================================================
    # Panel C: Parallel Efficiency T_1 / (p * T_p)
    # =========================================================================
    style_axes(ax_eff, font_scale)
    ax_eff.set_xlim(0.75, 10.35 if layout_mode == "square" else 10.15)
    ax_eff.set_ylim(0.0, 122.0)
    ax_eff.set_yticks([0, 20, 40, 60, 80, 100, 120])
    ax_eff.yaxis.set_major_formatter(mticker.FuncFormatter(lambda v, _: f"{int(v)}%"))

    ax_eff.axhline(100.0, color=NAVY, linestyle="--", linewidth=1.25, alpha=0.65, zorder=2)
    ax_eff.text(
        8.05,
        103.0,
        "Ideal linear scaling (100%)",
        fontsize=7.3 * font_scale,
        color=NAVY,
        ha="right",
        va="bottom",
        style="italic",
    )
    # Subtle highlight band around recommended typical 6 threads
    ax_eff.axvspan(5.65, 6.35, color="#0B93C7", alpha=0.09, zorder=1)

    eff_labels: List[Tuple[float, str, str]] = []
    for st in DATASET_STYLES:
        did = st["id"]
        d = data[did]
        t1 = d["rs_s"][1]
        effs = [100.0 * t1 / (t * d["rs_s"][t]) for t in THREADS]
        s8 = t1 / d["rs_s"][8]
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

    for yo, yp, txt, col in spread_labels_linear(eff_labels, 8.2, 8.0, 82.0):
        ax_eff.annotate(
            txt,
            xy=(8.08, yo),
            xytext=(8.24, yp),
            fontsize=7.1 * font_scale,
            fontweight="bold",
            color=col,
            va="center",
            arrowprops={"arrowstyle": "-", "color": col, "lw": 0.55, "alpha": 0.45}
            if abs(yp - yo) > 2.0
            else None,
        )

    lidar_ids = ["muncie", "spring_creek", "ras70_mosaic", "lake_maurepas"]
    eff4_vals = [100.0 * data[k]["rs_s"][1] / (4 * data[k]["rs_s"][4]) for k in lidar_ids]
    eff6_vals = [100.0 * data[k]["rs_s"][1] / (6 * data[k]["rs_s"][6]) for k in lidar_ids]
    cap6_vals = [100.0 * data[k]["rs_s"][8] / data[k]["rs_s"][6] for k in lidar_ids]
    cap4_vals = [100.0 * data[k]["rs_s"][8] / data[k]["rs_s"][4] for k in lidar_ids]
    logan_eff4 = 100.0 * data["logan"]["rs_s"][1] / (4 * data["logan"]["rs_s"][4])
    r70_eff2 = 100.0 * data["ras70_mosaic"]["rs_s"][1] / (2 * data["ras70_mosaic"]["rs_s"][2])
    extra_eff_line = (
        f"• RAS70 2T {r70_eff2:.0f}%: tiled Priority-Flood L3 cache"
        if r70_eff2 > 100.0
        else f"• Logan 1.6M at 4T: {logan_eff4:.0f}% eff."
    )
    ax_eff.text(
        1.00,
        4.5,
        f"36M–608M LiDAR (Logan 1.6M: {logan_eff4:.0f}% at 4T):\n"
        f"• 6T (typical): {min(cap6_vals):.0f}–{max(cap6_vals):.0f}% of 8T ({min(eff6_vals):.0f}–{max(eff6_vals):.0f}% eff.)\n"
        f"• 4T: {min(cap4_vals):.0f}–{max(cap4_vals):.0f}% of 8T ({min(eff4_vals):.0f}–{max(eff4_vals):.0f}% eff.)\n"
        f"{extra_eff_line}",
        fontsize=6.5 * font_scale,
        color=SLATE_DARK,
        va="bottom",
        bbox={"boxstyle": "round,pad=0.26", "facecolor": BG_CARD, "edgecolor": BORDER_COLOR, "alpha": 0.95},
    )
    ax_eff.set_title(
        "C. Parallel Efficiency  T₁/(p·Tₚ)  (8T vs 1T)" if layout_mode == "square" else "C. Parallel Efficiency  T₁ / (p · Tₚ)  (8T vs 1T in parens)",
        fontsize=(9.6 if layout_mode == "square" else 10.1) * font_scale,
        fontweight="bold",
        color=NAVY,
        loc="left",
        pad=7,
    )
    ax_eff.set_xlabel("RAYON_NUM_THREADS (p)", fontsize=8.5 * font_scale, color=SLATE_DARK)
    ax_eff.set_ylabel("Parallel efficiency (%)", fontsize=8.5 * font_scale, color=SLATE_DARK)

    # =========================================================================
    # Panel D: Peak Memory (GiB, log scale) vs Threads with C++ baselines
    # =========================================================================
    style_axes(ax_mem, font_scale)
    ax_mem.set_yscale("log")
    ax_mem.set_xlim(0.75, 10.30 if layout_mode == "square" else 10.10)
    max_mem_gib = max(
        max(data[st["id"]]["cpp_4r_gib"], max(data[st["id"]]["rs_gib"].values()))
        for st in DATASET_STYLES
    )
    min_mem_gib = min(min(data[st["id"]]["rs_gib"].values()) for st in DATASET_STYLES)
    ax_mem.set_ylim(min_mem_gib * 0.65, max_mem_gib * 1.75)
    ax_mem.set_yticks([0.02, 0.05, 0.1, 0.2, 0.5, 1, 2, 5, 10, 20])
    ax_mem.yaxis.set_major_formatter(mticker.FuncFormatter(lambda v, _: f"{v:g}"))

    combined_mem: List[Tuple[float, str, str]] = []
    for st in DATASET_STYLES:
        did = st["id"]
        d = data[did]
        mems = [d["rs_gib"][t] for t in THREADS]
        ax_mem.plot(
            THREADS,
            mems,
            color=st["color"],
            marker=st["marker"],
            linewidth=st["lw"],
            markersize=st["ms"],
            zorder=st["zorder"],
        )
        if len(d["cpp_ranks_gib"]) > 1:
            rk_x = sorted(d["cpp_ranks_gib"].keys())
            rk_y = [d["cpp_ranks_gib"][r] for r in rk_x]
            ax_mem.plot(
                rk_x,
                rk_y,
                color=st["color"],
                linestyle="--",
                marker=st["marker"],
                markersize=st["ms"] * 0.65,
                markerfacecolor="white",
                linewidth=1.25,
                alpha=0.78,
                zorder=2,
            )
            cpp_end = rk_y[-1]
        else:
            cpp_end = d["cpp_4r_gib"]
            ax_mem.hlines(
                cpp_end,
                1.0,
                8.0,
                colors=st["color"],
                linestyles="--",
                linewidth=1.2,
                alpha=0.68,
                zorder=2,
            )
        combined_mem.append((cpp_end, f"C++ {cpp_end:.2f}" if cpp_end < 10 else f"C++ {cpp_end:.1f}", st["color"]))
        rs_end = d["rs_gib"][8]
        rs_str = f"{rs_end:.3f}" if rs_end < 0.1 else f"{rs_end:.2f}"
        combined_mem.append((rs_end, f"{rs_str} GiB", st["color"]))

    for yo, yp, txt, col in spread_labels_log(combined_mem, 0.20, min_mem_gib * 0.8, max_mem_gib * 1.45):
        is_cpp = txt.startswith("C++")
        ax_mem.annotate(
            txt,
            xy=(8.08, yo),
            xytext=(8.24, yp),
            fontsize=(6.8 if is_cpp else 7.2) * font_scale,
            fontweight="normal" if is_cpp else "bold",
            color=col,
            alpha=0.88 if is_cpp else 1.0,
            va="center",
            arrowprops={"arrowstyle": "-", "color": col, "lw": 0.50, "alpha": 0.40}
            if abs(np.log10(yp) - np.log10(yo)) > 0.04
            else None,
        )

    pct_savings = [100.0 * (1.0 - data[st["id"]]["rs_gib"][8] / data[st["id"]]["cpp_4r_gib"]) for st in DATASET_STYLES]
    lm_cpp_tag = "partial C++" if data["lake_maurepas"]["cpp_timed_out"] else "C++"
    ax_mem.text(
        1.05,
        10.8,
        f"{min(pct_savings):.0f}–{max(pct_savings):.0f}% lower peak RAM than C++ (fused pipeline)\n"
        f"(Maurepas 608M: {data['lake_maurepas']['rs_gib'][8]:.2f} vs {data['lake_maurepas']['cpp_4r_gib']:.1f} GiB {lm_cpp_tag}; flat 1T→8T)",
        fontsize=6.7 * font_scale,
        color=SLATE_DARK,
        va="center",
        bbox={"boxstyle": "round,pad=0.28", "facecolor": BG_CARD, "edgecolor": BORDER_COLOR, "alpha": 0.94},
    )
    ax_mem.set_title(
        "D. Peak Memory (GiB, log) vs Threads / Ranks" if layout_mode == "square" else "D. Peak Memory (GiB, log scale) vs Threads / Ranks",
        fontsize=(9.6 if layout_mode == "square" else 10.1) * font_scale,
        fontweight="bold",
        color=NAVY,
        loc="left",
        pad=7,
    )
    ax_mem.set_xlabel("RAYON_NUM_THREADS / MPI ranks", fontsize=8.5 * font_scale, color=SLATE_DARK)
    ax_mem.set_ylabel("Peak working set (GiB)", fontsize=8.5 * font_scale, color=SLATE_DARK)

    # ---- Footer ----
    lm_pit_s = bundle["stage_share_chain3"]["lake_maurepas"]["cpp"]["pitremove"]
    lm_d8_s = bundle["stage_share_chain3"]["lake_maurepas"]["cpp"]["d8flowdir"]
    lm_tot_s = data["lake_maurepas"]["cpp_4r_s"]
    lm_gib = data["lake_maurepas"]["cpp_4r_gib"]
    if layout_mode == "square":
        footer = (
            "Measured medians (n = 5 interleaved rounds, warm-up discarded) on quiet 8-core Xeon W-1370P Windows 11 host (B: NVMe).\n"
            "taudem-fast 0.1.1 (fused pipeline, --mode in-memory) vs C++ TauDEM 5.3.7 + MS-MPI (summed worker PeakWorkingSetSize; 1 GiB = 1,024 MiB).\n"
            f"*Lake Maurepas C++ 4r: PitRemove {lm_pit_s:.0f} s ({lm_gib:.1f} GiB observed peak) + D8FlowDir stopped at {lm_d8_s:,.0f} s cap (>{lm_tot_s:,.0f} s; AreaD8 unrun).\n"
            "All 5 DEMs × 5 thread counts verified exact (0 differing cells, 0 mask mismatch) across 1–8 threads; exact vs C++ TauDEM on completed terrains (see report)."
        )
        foot_fs = 6.7 * font_scale
    elif layout_mode in ("linkedin", "x"):
        footer = (
            "taudem-fast 0.1.1 (fused pipeline, --mode in-memory, n = 5 medians) vs C++ TauDEM 5.3.7 + MS-MPI on quiet 8-core Xeon W-1370P Windows 11 host.\n"
            f"*Lake Maurepas C++ 4r: PitRemove {lm_pit_s:.0f} s ({lm_gib:.1f} GiB observed peak) + D8FlowDir stopped at {lm_d8_s:,.0f} s cap (>{lm_tot_s:,.0f} s; AreaD8 unrun). "
            "Memory = Windows kernel PeakWorkingSetSize (summed across C++ MPI ranks); 1 GiB = 1,024 MiB. Cross-thread exact across 1–8 threads."
        )
        foot_fs = 6.7 * font_scale
    else:
        footer = (
            "Measured medians (n = 5 interleaved rounds, warm-up discarded) on quiet 8-core Xeon W-1370P Windows 11 host (24 GiB RAM, B: NVMe); "
            "cross-thread exact across 1–8 threads (exact vs C++ on completed terrains; see report).\n"
            f"C++ TauDEM 5.3.7 + MS-MPI on same host (1–8r Logan/Spring Crk; 4r Muncie/RAS70/Maurepas). "
            f"*Maurepas C++ 4r: PitRemove {lm_pit_s:.0f} s ({lm_gib:.1f} GiB peak) + D8FlowDir stopped at {lm_d8_s:,.0f} s cap (>{lm_tot_s:,.0f} s; AreaD8 unrun).\n"
            "Memory = Windows kernel PeakWorkingSetSize (single process for taudem-fast; summed worker processes for C++ MPI), 1 GiB = 1,024 MiB."
        )
        foot_fs = 6.9 * font_scale

    fig.text(
        0.025,
        0.013,
        footer,
        fontsize=foot_fs,
        color=SLATE_MUTED,
        va="bottom",
        ha="left",
        linespacing=1.32,
    )

    return save_optimized_png(fig, out_path, dpi=dpi, max_kb=max_kb)


def render_per_step_figure(
    bundle: Dict[str, Any],
    out_path: Path,
    figsize: Tuple[float, float] = (12.8, 5.4),
    dpi: int = 160,
    max_kb: int | None = 350,
) -> Tuple[int, int, int]:
    """Render 2-panel per-step dominance and 7-tool scaling figure."""
    plt.rcParams.update(
        {
            "font.family": "DejaVu Sans",
            "axes.edgecolor": BORDER_COLOR,
            "figure.facecolor": BG_CARD,
        }
    )
    fig = plt.figure(figsize=figsize, dpi=dpi, facecolor=BG_CARD)
    gs = fig.add_gridspec(1, 2, left=0.125, right=0.975, top=0.72, bottom=0.16, wspace=0.24)
    ax_dom = fig.add_subplot(gs[0, 0])
    ax_tools = fig.add_subplot(gs[0, 1])

    share = bundle["stage_share_chain3"]
    completed_cpp_d8_pcts = [
        100.0 * share[k]["cpp"]["d8flowdir"] / (share[k]["cpp"]["pitremove"] + share[k]["cpp"]["d8flowdir"] + share[k]["cpp"]["aread8"])
        for k in ("muncie", "spring_creek", "ras70_mosaic", "lake_maurepas")
        if not share[k]["cpp"].get("d8_capped")
    ]
    pit_2t_scale = bundle["per_step_ras70"]["pitremove"][1] / bundle["per_step_ras70"]["pitremove"][2]

    fig.text(
        0.025,
        0.955,
        "Per-Step Breakdown: C++ D8FlowDir Dominance vs TauDEM-fast 7-Tool Scaling",
        fontsize=13.5,
        fontweight="bold",
        color=NAVY,
        va="top",
    )
    fig.text(
        0.025,
        0.892,
        f"Left: On completed chains, C++ spends {min(completed_cpp_d8_pcts):.0f}–{max(completed_cpp_d8_pcts):.1f}% of wall time in D8FlowDir flat resolution; taudem-fast balances all three stages. Right: 7-tool scaling (83.2M cells).",
        fontsize=8.6,
        color=SLATE_MID,
        va="top",
    )

    # Panel A: Horizontal stacked bar share for completed chains; hatched stopped bar for capped Maurepas C++
    labels = [
        "Muncie 35.8M\n(73% flat)",
        "Spring Crk 55.5M\n(13% flat)",
        "RAS70 83.2M\n(17% flat)",
        "Maurepas 608M\n(48% flat)*",
    ]
    ids = ["muncie", "spring_creek", "ras70_mosaic", "lake_maurepas"]

    ax_dom.set_facecolor(BG_SUBTLE)
    ax_dom.grid(True, axis="x", color=GRID_COLOR, linewidth=0.8, zorder=0)
    for sp in ("top", "right"):
        ax_dom.spines[sp].set_visible(False)
    for sp in ("left", "bottom"):
        ax_dom.spines[sp].set_color(BORDER_COLOR)

    y_pos = np.arange(len(ids))
    h = 0.34
    c_pit, c_d8, c_ad8 = "#0B93C7", "#C84B14", "#1E8E62"

    for i, did in enumerate(ids):
        for offset, key, tag in [(+h / 2 + 0.02, "cpp", "C++ 4r"), (-h / 2 - 0.02, "rs6", "Rust 6T")]:
            st = share[did][key]
            tot = st["pitremove"] + st["d8flowdir"] + st["aread8"]
            y = y_pos[i] + offset
            if st.get("d8_capped"):
                # Do not normalize an unfinished run into completed-chain percentages; show hatched stopped bar.
                ax_dom.barh(
                    y,
                    100.0,
                    height=h,
                    left=0,
                    color="#E2E8F0",
                    edgecolor=c_d8,
                    linewidth=1.0,
                    hatch="///",
                    zorder=3,
                )
                ax_dom.text(
                    50.0,
                    y,
                    f"Stopped at {st['d8flowdir']:,.0f}s D8 cap (Pit {st['pitremove']:.0f}s; AreaD8 unrun)",
                    va="center",
                    ha="center",
                    fontsize=6.6,
                    color=SLATE_DARK,
                    fontweight="bold",
                    bbox={"boxstyle": "round,pad=0.14", "facecolor": BG_CARD, "edgecolor": "none", "alpha": 0.92},
                    zorder=4,
                )
                ax_dom.text(101.5, y, f"{tag}: >{tot:.0f}s*", va="center", ha="left", fontsize=7.6, color=SLATE_DARK)
            else:
                p_pit = 100.0 * st["pitremove"] / tot
                p_d8 = 100.0 * st["d8flowdir"] / tot
                p_ad8 = 100.0 * st["aread8"] / tot
                ax_dom.barh(y, p_pit, height=h, left=0, color=c_pit, edgecolor="white", linewidth=0.6, zorder=3)
                ax_dom.barh(y, p_d8, height=h, left=p_pit, color=c_d8, edgecolor="white", linewidth=0.6, zorder=3)
                ax_dom.barh(y, p_ad8, height=h, left=p_pit + p_d8, color=c_ad8, edgecolor="white", linewidth=0.6, zorder=3)
                tot_lbl = f"{tot:.0f}s" if tot >= 100 else f"{tot:.2f}s"
                ax_dom.text(101.5, y, f"{tag}: {tot_lbl}", va="center", ha="left", fontsize=7.6, color=SLATE_DARK, fontweight="bold" if key == "rs6" else "normal")
                if p_d8 >= 22:
                    pct_txt = f"{p_d8:.1f}%" if p_d8 > 99.0 else f"{p_d8:.0f}%"
                    ax_dom.text(p_pit + p_d8 / 2, y, pct_txt, va="center", ha="center", fontsize=7.2, color="white", fontweight="bold", zorder=4)

    ax_dom.set_yticks(y_pos)
    ax_dom.set_yticklabels(labels, fontsize=8.3, color=SLATE_DARK)
    ax_dom.invert_yaxis()
    ax_dom.set_xlim(0, 138)
    ax_dom.set_xticks([0, 20, 40, 60, 80, 100])
    ax_dom.xaxis.set_major_formatter(mticker.FuncFormatter(lambda v, _: f"{int(v)}%"))
    ax_dom.set_xlabel("Share of completed 3-step chain wall time (%)", fontsize=8.5, color=SLATE_DARK)
    ax_dom.set_title("A. Stage Time Share (Completed Chains): C++ 4r vs taudem-fast 6T", fontsize=9.5, fontweight="bold", color=NAVY, loc="left", pad=8)

    bar_handles = [
        plt.Rectangle((0, 0), 1, 1, facecolor=c_pit, label="PitRemove"),
        plt.Rectangle((0, 0), 1, 1, facecolor=c_d8, label="D8FlowDir (flat routing)"),
        plt.Rectangle((0, 0), 1, 1, facecolor=c_ad8, label="AreaD8"),
        plt.Rectangle((0, 0), 1, 1, facecolor="#E2E8F0", edgecolor=c_d8, hatch="///", label="Stopped at timeout cap"),
    ]
    fig.legend(
        handles=bar_handles,
        loc="upper left",
        bbox_to_anchor=(0.125, 0.842),
        ncol=4,
        frameon=True,
        facecolor=BG_SUBTLE,
        edgecolor=BORDER_COLOR,
        fontsize=7.6,
        columnspacing=1.0,
        borderpad=0.35,
    )

    # Panel B: Scaling vs 1T for all 7 ported tools on ras70_mosaic (83.2M cells)
    style_axes(ax_tools, 1.0)
    per_step = bundle["per_step_ras70"]
    tool_styles = [
        ("pitremove", "pitremove (tiled flood)", "#0B93C7", "o", 2.3),
        ("d8flowdir", "d8flowdir", "#C84B14", "s", 2.3),
        ("aread8", "aread8", "#1E8E62", "^", 2.1),
        ("threshold", "threshold", "#0F766E", "D", 1.8),
        ("dinfflowdir", "dinfflowdir", "#D97706", "v", 1.9),
        ("streamnet", "streamnet (rank-emul.)", "#7B3FBF", "P", 1.9),
        ("areadinf", "areadinf", "#475569", "X", 1.9),
    ]
    ax_tools.plot(THREADS, THREADS, color=NAVY, linestyle="--", linewidth=1.2, alpha=0.55, zorder=2, label="Ideal linear (p×)")
    ax_tools.axvspan(5.65, 6.35, color="#0B93C7", alpha=0.09, zorder=1)
    lbls: List[Tuple[float, str, str]] = []
    for key, lbl, col, mk, lw in tool_styles:
        t1 = per_step[key][1]
        sc = [t1 / per_step[key][t] for t in THREADS]
        ax_tools.plot(THREADS, sc, color=col, marker=mk, linewidth=lw, markersize=5.5, label=lbl, zorder=5)
        lbls.append((sc[-1], f"{sc[-1]:.2f}× ({per_step[key][8]:.1f}s)", col))

    ax_tools.set_xlim(0.75, 10.65)
    ax_tools.set_ylim(0.5, 8.6)
    ax_tools.set_yticks([1, 2, 3, 4, 5, 6, 7, 8])
    ax_tools.yaxis.set_major_formatter(mticker.FuncFormatter(lambda v, _: f"{int(v)}×"))
    for yo, yp, txt, col in spread_labels_linear(lbls, 0.48, 0.9, 8.1):
        ax_tools.annotate(
            txt,
            xy=(8.08, yo),
            xytext=(8.24, yp),
            fontsize=7.3,
            fontweight="bold",
            color=col,
            va="center",
            arrowprops={"arrowstyle": "-", "color": col, "lw": 0.55, "alpha": 0.45}
            if abs(yp - yo) > 0.15
            else None,
        )
    ax_tools.legend(loc="upper left", frameon=True, facecolor=BG_CARD, edgecolor=BORDER_COLOR, fontsize=7.3, ncol=1)
    ax_tools.set_title("B. Per-Tool Thread Scaling (T₁ / Tₚ) on HEC-RAS 7.0 Mosaic (83.2M)", fontsize=9.9, fontweight="bold", color=NAVY, loc="left", pad=8)
    ax_tools.set_xlabel("RAYON_NUM_THREADS (p)", fontsize=8.5, color=SLATE_DARK)
    ax_tools.set_ylabel("Speedup vs 1 thread (T₁ / Tₚ)", fontsize=8.5, color=SLATE_DARK)

    lm_cpp = share["lake_maurepas"]["cpp"]
    fig.text(
        0.025,
        0.022,
        f"Measured medians (n = 5) on quiet 8-core Xeon W-1370P Windows 11 host. *Lake Maurepas C++ 4r: PitRemove finished in {lm_cpp['pitremove']:.0f} s; D8FlowDir stopped at the {lm_cpp['d8flowdir']:,.0f} s cap (AreaD8 unrun; excluded from percentage shares).\n"
        f"pitremove exceeds linear scaling at 2T–6T ({pit_2t_scale:.2f}× at 2T) because T >= 2 switches from whole-grid to tile-parallel 512×512 Priority-Flood with L2/L3 cache locality.",
        fontsize=7.2,
        color=SLATE_MUTED,
        va="bottom",
        ha="left",
        linespacing=1.32,
    )
    return save_optimized_png(fig, out_path, dpi=dpi, max_kb=max_kb)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--summary-json", type=Path, default=None, help="Optional benchmark summary.json path.")
    parser.add_argument(
        "--docs-out",
        type=Path,
        default=Path("docs/assets/taudem-fast/taudem-fast-thread-scaling.png"),
        help="Output path for the main 4-panel MkDocs figure (< 500 KB).",
    )
    parser.add_argument(
        "--per-step-out",
        type=Path,
        default=Path("docs/assets/taudem-fast/taudem-fast-per-step-scaling.png"),
        help="Output path for the 2-panel per-step figure (< 350 KB).",
    )
    parser.add_argument(
        "--social-dir",
        type=Path,
        default=None,
        help="Optional directory for 1200x627, 1600x900, and 1080x1080 social PNGs.",
    )
    args = parser.parse_args(argv)
    bundle = load_summary(args.summary_json)

    w, h, sz = render_4panel_figure(
        bundle,
        args.docs_out,
        figsize=(12.8, 8.6),
        dpi=160,
        font_scale=1.0,
        layout_mode="docs",
        max_kb=490,
    )
    print(f"docs-4panel: {args.docs_out} ({w}x{h}, {sz / 1024:.1f} KB)")

    if args.per_step_out:
        w, h, sz = render_per_step_figure(bundle, args.per_step_out, max_kb=340)
        print(f"docs-per-step: {args.per_step_out} ({w}x{h}, {sz / 1024:.1f} KB)")

    if args.social_dir is not None:
        args.social_dir.mkdir(parents=True, exist_ok=True)
        social_specs = [
            ("taudem-fast-thread-scaling-1200x627.png", (12.0, 6.27), 100, 0.87, "linkedin"),
            ("taudem-fast-thread-scaling-1600x900.png", (16.0, 9.0), 100, 1.12, "x"),
            ("taudem-fast-thread-scaling-1080x1080.png", (10.8, 10.8), 100, 0.96, "square"),
        ]
        for fname, fsz, dpi, fs, mode in social_specs:
            p = args.social_dir / fname
            w, h, sz = render_4panel_figure(bundle, p, figsize=fsz, dpi=dpi, font_scale=fs, layout_mode=mode, max_kb=None)
            print(f"social-{mode}: {p} ({w}x{h}, {sz / 1024:.1f} KB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
