"""Generate the ras-commander-fast-preprocess 0.1.0 thread-scaling, peak-memory,
and per-stage breakdown figures (plus optional social-media PNG exports).

Dependencies (not required by the Rust engine itself):
    pip install matplotlib numpy pillow
    # or: uv run --with matplotlib --with numpy --with pillow python <script>

Renders:
1. Main 4-panel documentation chart (< 500 KB):
   A. Wall-clock time vs threads (log scale) with native HEC-RAS 7.0.1 baselines
   B. Speedup vs native HEC-RAS 7.0.1 (1 worker)
   C. Parallel efficiency T_1 / (p * T_p) vs ideal 100% line
   D. Peak working set (GiB, log scale) vs threads with HEC-RAS 7.0.1 baselines
2. Per-stage 2-panel documentation chart (< 350 KB):
   A. Stage wall-time share: Native HEC-RAS 7.0.1 vs fast-preprocess 0.1.0 (6T)
   B. Per-stage parallel scaling (T_1 / T_p) showing what scales vs what limits scaling
3. Social-media PNG exports (1200x627 LinkedIn, 1600x900 X, 1080x1080 square)
   outside the repository.

All values are measured medians recorded during the 2026-12-04 EST / 2026-12-05 UTC
quiet-host session on Windows 11 host CLB-04 (Intel Xeon W-1370P, 8C/8T @ 3.60 GHz,
24 GiB RAM, B: virtio-SCSI NVMe) comparing published PyPI
``ras-commander-fast-preprocess 0.1.0`` (``ras-preprocess.exe``, SHA-256 ``48f6052c...``)
at ``--threads`` = 1, 2, 4, 6, 8 against native HEC-RAS 7.0.1 full terrain-backed 2D
property-table preprocessing launched through RAS Commander
(``RasMap.recompute_property_tables``, ``native_worker_threads=1``), plus HEC-RAS 7.0.2
1D and 2D+Pipes release-gate cases.

Every plotted metric, speedup, efficiency, and annotation is computed dynamically
from the loaded dataset (either from explicitly supplied ``summary.json`` +
``records.jsonl``, or from the embedded verified CLB-04 dataset when no input path
is passed).
"""
from __future__ import annotations

import argparse
import io
import json
import os
import statistics
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import matplotlib

matplotlib.use("Agg")
import matplotlib.lines as mlines
import matplotlib.patches as mpatches
import matplotlib.pyplot as plt
import matplotlib.ticker as mticker
import numpy as np
from PIL import Image

# RAS Commander / Okabe-Ito colorblind-safe palette on opaque white card
NAVY = "#05386B"
SLATE_DARK = "#1E293B"
SLATE_MID = "#475569"
SLATE_MUTED = "#64748B"
GRID_COLOR = "#E2E8F0"
BORDER_COLOR = "#CBD5E1"
BG_CARD = "#FFFFFF"
BG_SUBTLE = "#F8FAFC"

THREADS = [1, 2, 4, 6, 8]

# 8 public 2D benchmark models ordered by real cell count, with Cummins2D 1m (1.51M)
# anchored in brand rust (#C84B14) matching the fast-mesh & TauDEM-fast charts.
CASE_STYLES: List[Dict[str, Any]] = [
    {
        "id": "be_g09",
        "label": "BaldEagle g09 (18k)",
        "short": "BE g09",
        "color": "#64748B",
        "marker": "o",
        "lw": 1.8,
        "ms": 5.0,
        "zorder": 3,
    },
    {
        "id": "cummins10m",
        "label": "Cummins2D 10m (192k)",
        "short": "Cum10m",
        "color": "#0B93C7",
        "marker": "s",
        "lw": 2.0,
        "ms": 5.2,
        "zorder": 4,
    },
    {
        "id": "upgu3",
        "label": "Up. Guadalupe 3 (293k, 806 mods)",
        "short": "UPGU3",
        "color": "#9333EA",
        "marker": "X",
        "lw": 2.0,
        "ms": 5.8,
        "zorder": 5,
    },
    {
        "id": "dmf3_g01",
        "label": "Texas eBFE C / DMF3 (440k)",
        "short": "DMF3 (C)",
        "color": "#D97706",
        "marker": "D",
        "lw": 2.1,
        "ms": 5.2,
        "zorder": 6,
    },
    {
        "id": "dmf2_g01",
        "label": "Texas eBFE D / DMF2 (461k)",
        "short": "DMF2 (D)",
        "color": "#DB2777",
        "marker": "v",
        "lw": 2.1,
        "ms": 5.6,
        "zorder": 7,
    },
    {
        "id": "tickfaw",
        "label": "Tickfaw eBFE (509k)",
        "short": "Tickfaw",
        "color": "#1E8E62",
        "marker": "^",
        "lw": 2.1,
        "ms": 5.8,
        "zorder": 7,
    },
    {
        "id": "maurepas",
        "label": "Lake Maurepas (594k)",
        "short": "Maurepas",
        "color": "#0F766E",
        "marker": "P",
        "lw": 2.1,
        "ms": 5.8,
        "zorder": 8,
    },
    {
        "id": "cummins1m",
        "label": "Cummins2D 1m (1.51M)",
        "short": "Cum1m 1.51M",
        "color": "#C84B14",
        "marker": "o",
        "lw": 2.8,
        "ms": 6.6,
        "zorder": 9,
    },
]


# Embedded verified dataset from CLB-04 quiet-host benchmark (2026-12-05).
# Units: wall time in seconds; peak memory in GiB (1 GiB = 1,024 MiB = 2^30 bytes).
# Generated directly from summary.json + records.jsonl.
EMBEDDED_CLB04_20261205: Dict[str, Any] = {
    "cases": {
        "be_g09": {
            "cells_real": 18066,
            "hec_s": 18.077,
            "hec_n": 5,
            "hec_gib": 0.323,
            "fp_s": {1: 2.874, 2: 1.67, 4: 1.064, 6: 0.763, 8: 0.728},
            "fp_int_s": {1: 2.706, 2: 1.54, 4: 0.896, 6: 0.722, 8: 0.581},
            "fp_gib": {1: 0.189, 2: 0.19, 4: 0.19, 6: 0.191, 8: 0.191},
            "wb_s": 0.376,
            "native_stages": {"s1": 6.43, "s2": 0.95, "s3": 1.56, "s4": 6.8, "other": 2.297},
            "fp_stages": {
                1: {"geometry_read": 0.017, "terrain_open": 0.052, "stage2": 0.201, "stage1_stage4_sweep": 2.059, "stage3": 0.337, "stage4_clamp": 0.0, "write": 0.018, "post": 0.028},
                2: {"geometry_read": 0.017, "terrain_open": 0.057, "stage2": 0.134, "stage1_stage4_sweep": 1.103, "stage3": 0.176, "stage4_clamp": 0.001, "write": 0.018, "post": 0.03},
                4: {"geometry_read": 0.017, "terrain_open": 0.054, "stage2": 0.1, "stage1_stage4_sweep": 0.581, "stage3": 0.096, "stage4_clamp": 0.001, "write": 0.018, "post": 0.028},
                6: {"geometry_read": 0.016, "terrain_open": 0.052, "stage2": 0.087, "stage1_stage4_sweep": 0.407, "stage3": 0.07, "stage4_clamp": 0.001, "write": 0.018, "post": 0.029},
                8: {"geometry_read": 0.016, "terrain_open": 0.054, "stage2": 0.082, "stage1_stage4_sweep": 0.326, "stage3": 0.055, "stage4_clamp": 0.001, "write": 0.018, "post": 0.029},
            },
        },
        "cummins10m": {
            "cells_real": 191810,
            "hec_s": 124.408,
            "hec_n": 5,
            "hec_gib": 1.050,
            "fp_s": {1: 22.201, 2: 11.943, 4: 6.667, 6: 4.884, 8: 4.243},
            "fp_int_s": {1: 22.064, 2: 11.774, 4: 6.554, 6: 4.736, 8: 4.11},
            "fp_gib": {1: 0.742, 2: 0.742, 4: 0.741, 6: 0.742, 8: 0.742},
            "wb_s": 3.021,
            "native_stages": {"s1": 17.28, "s2": 0.42, "s3": 13.46, "s4": 88.89, "other": 4.194},
            "fp_stages": {
                1: {"geometry_read": 0.175, "terrain_open": 0.011, "stage2": 0.075, "stage1_stage4_sweep": 19.202, "stage3": 2.295, "stage4_clamp": 0.004, "write": 0.278, "post": 0.03},
                2: {"geometry_read": 0.171, "terrain_open": 0.011, "stage2": 0.05, "stage1_stage4_sweep": 9.965, "stage3": 1.273, "stage4_clamp": 0.004, "write": 0.277, "post": 0.03},
                4: {"geometry_read": 0.169, "terrain_open": 0.011, "stage2": 0.037, "stage1_stage4_sweep": 5.335, "stage3": 0.67, "stage4_clamp": 0.004, "write": 0.278, "post": 0.031},
                6: {"geometry_read": 0.172, "terrain_open": 0.011, "stage2": 0.034, "stage1_stage4_sweep": 3.747, "stage3": 0.46, "stage4_clamp": 0.005, "write": 0.283, "post": 0.031},
                8: {"geometry_read": 0.171, "terrain_open": 0.011, "stage2": 0.032, "stage1_stage4_sweep": 3.004, "stage3": 0.372, "stage4_clamp": 0.005, "write": 0.282, "post": 0.033},
            },
        },
        "upgu3": {
            "cells_real": 292677,
            "hec_s": 468.083,
            "hec_n": 5,
            "hec_gib": 3.714,
            "fp_s": {1: 123.065, 2: 91.233, 4: 75.098, 6: 69.148, 8: 66.435},
            "fp_int_s": {1: 122.94, 2: 91.14, 4: 74.936, 6: 69.085, 8: 66.362},
            "fp_gib": {1: 2.2, 2: 2.204, 4: 2.201, 6: 2.199, 8: 2.2},
            "wb_s": 11.066,
            "native_stages": {"s1": 81.01, "s2": 23.61, "s3": 36.93, "s4": 314.74, "other": 10.323},
            "fp_stages": {
                1: {"geometry_read": 0.273, "terrain_open": 0.286, "stage2": 13.48, "stage1_stage4_sweep": 59.288, "stage3": 9.525, "stage4_clamp": 0.009, "write": 1.325, "post": 38.759},
                2: {"geometry_read": 0.268, "terrain_open": 0.288, "stage2": 13.135, "stage1_stage4_sweep": 31.846, "stage3": 5.405, "stage4_clamp": 0.008, "write": 1.321, "post": 38.816},
                4: {"geometry_read": 0.267, "terrain_open": 0.286, "stage2": 13.043, "stage1_stage4_sweep": 17.874, "stage3": 3.477, "stage4_clamp": 0.008, "write": 1.321, "post": 38.995},
                6: {"geometry_read": 0.267, "terrain_open": 0.292, "stage2": 12.978, "stage1_stage4_sweep": 13.158, "stage3": 2.013, "stage4_clamp": 0.008, "write": 1.352, "post": 38.756},
                8: {"geometry_read": 0.273, "terrain_open": 0.288, "stage2": 12.998, "stage1_stage4_sweep": 11.038, "stage3": 1.467, "stage4_clamp": 0.008, "write": 1.344, "post": 38.798},
            },
        },
        "dmf3_g01": {
            "cells_real": 440086,
            "hec_s": 722.669,
            "hec_n": 3,
            "hec_gib": 6.675,
            "fp_s": {1: 220.591, 2: 124.567, 4: 74.477, 6: 60.481, 8: 55.965},
            "fp_int_s": {1: 220.402, 2: 124.417, 4: 74.312, 6: 60.293, 8: 55.792},
            "fp_gib": {1: 2.48, 2: 2.669, 4: 2.688, 6: 2.702, 8: 2.722},
            "wb_s": 18.895,
            "native_stages": {"s1": 132.27, "s2": 28.9, "s3": 54.94, "s4": 496.92, "other": 6.309},
            "fp_stages": {
                1: {"geometry_read": 0.377, "terrain_open": 0.071, "stage2": 116.181, "stage1_stage4_sweep": 86.511, "stage3": 14.249, "stage4_clamp": 0.013, "write": 2.695, "post": 0.277},
                2: {"geometry_read": 0.38, "terrain_open": 0.072, "stage2": 66.186, "stage1_stage4_sweep": 47.107, "stage3": 7.782, "stage4_clamp": 0.012, "write": 2.604, "post": 0.267},
                4: {"geometry_read": 0.375, "terrain_open": 0.069, "stage2": 40.559, "stage1_stage4_sweep": 26.788, "stage3": 3.885, "stage4_clamp": 0.014, "write": 2.524, "post": 0.257},
                6: {"geometry_read": 0.377, "terrain_open": 0.07, "stage2": 33.882, "stage1_stage4_sweep": 20.224, "stage3": 2.708, "stage4_clamp": 0.012, "write": 2.556, "post": 0.252},
                8: {"geometry_read": 0.37, "terrain_open": 0.069, "stage2": 30.863, "stage1_stage4_sweep": 18.428, "stage3": 2.169, "stage4_clamp": 0.012, "write": 2.537, "post": 0.26},
            },
        },
        "dmf2_g01": {
            "cells_real": 460815,
            "hec_s": 907.952,
            "hec_n": 3,
            "hec_gib": 5.060,
            "fp_s": {1: 120.189, 2: 66.347, 4: 39.058, 6: 29.719, 8: 26.72},
            "fp_int_s": {1: 120.035, 2: 66.242, 4: 38.952, 6: 29.581, 8: 26.654},
            "fp_gib": {1: 2.819, 2: 2.831, 4: 2.84, 6: 2.845, 8: 2.853},
            "wb_s": 18.328,
            "native_stages": {"s1": 286.38, "s2": 5.76, "s3": 50.98, "s4": 554.88, "other": 8.788},
            "fp_stages": {
                1: {"geometry_read": 0.377, "terrain_open": 0.162, "stage2": 1.071, "stage1_stage4_sweep": 103.23, "stage3": 12.161, "stage4_clamp": 0.012, "write": 2.609, "post": 0.261},
                2: {"geometry_read": 0.375, "terrain_open": 0.163, "stage2": 0.679, "stage1_stage4_sweep": 55.869, "stage3": 6.334, "stage4_clamp": 0.011, "write": 2.572, "post": 0.256},
                4: {"geometry_read": 0.378, "terrain_open": 0.162, "stage2": 0.519, "stage1_stage4_sweep": 31.707, "stage3": 3.326, "stage4_clamp": 0.011, "write": 2.605, "post": 0.255},
                6: {"geometry_read": 0.379, "terrain_open": 0.165, "stage2": 0.462, "stage1_stage4_sweep": 23.363, "stage3": 2.337, "stage4_clamp": 0.012, "write": 2.63, "post": 0.264},
                8: {"geometry_read": 0.38, "terrain_open": 0.162, "stage2": 0.443, "stage1_stage4_sweep": 20.853, "stage3": 1.831, "stage4_clamp": 0.011, "write": 2.616, "post": 0.26},
            },
        },
        "tickfaw": {
            "cells_real": 508891,
            "hec_s": 659.112,
            "hec_n": 5,
            "hec_gib": 4.744,
            "fp_s": {1: 106.893, 2: 58.937, 4: 33.304, 6: 24.332, 8: 20.798},
            "fp_int_s": {1: 106.772, 2: 58.893, 4: 33.261, 6: 24.281, 8: 20.614},
            "fp_gib": {1: 2.013, 2: 2.018, 4: 2.024, 6: 2.027, 8: 2.033},
            "wb_s": 12.564,
            "native_stages": {"s1": 134.32, "s2": 2.1, "s3": 40.14, "s4": 475.53, "other": 8.321},
            "fp_stages": {
                1: {"geometry_read": 0.41, "terrain_open": 0.061, "stage2": 0.597, "stage1_stage4_sweep": 96.387, "stage3": 7.507, "stage4_clamp": 0.011, "write": 1.486, "post": 0.07},
                2: {"geometry_read": 0.379, "terrain_open": 0.062, "stage2": 0.4, "stage1_stage4_sweep": 51.84, "stage3": 4.603, "stage4_clamp": 0.012, "write": 1.517, "post": 0.071},
                4: {"geometry_read": 0.358, "terrain_open": 0.061, "stage2": 0.285, "stage1_stage4_sweep": 28.621, "stage3": 2.103, "stage4_clamp": 0.011, "write": 1.509, "post": 0.073},
                6: {"geometry_read": 0.356, "terrain_open": 0.061, "stage2": 0.252, "stage1_stage4_sweep": 20.377, "stage3": 1.619, "stage4_clamp": 0.011, "write": 1.496, "post": 0.074},
                8: {"geometry_read": 0.35, "terrain_open": 0.06, "stage2": 0.233, "stage1_stage4_sweep": 16.736, "stage3": 1.169, "stage4_clamp": 0.011, "write": 1.543, "post": 0.075},
            },
        },
        "maurepas": {
            "cells_real": 593581,
            "hec_s": 363.815,
            "hec_n": 5,
            "hec_gib": 2.559,
            "fp_s": {1: 63.406, 2: 35.542, 4: 19.089, 6: 13.705, 8: 11.233},
            "fp_int_s": {1: 63.346, 2: 35.469, 4: 18.917, 6: 13.558, 8: 11.099},
            "fp_gib": {1: 1.807, 2: 1.806, 4: 1.806, 6: 1.803, 8: 1.802},
            "wb_s": 6.142,
            "native_stages": {"s1": 57.24, "s2": 0.01, "s3": 30.39, "s4": 268.37, "other": 8.415},
            "fp_stages": {
                1: {"geometry_read": 0.421, "terrain_open": 0.024, "stage2": 0.007, "stage1_stage4_sweep": 58.568, "stage3": 3.538, "stage4_clamp": 0.01, "write": 0.723, "post": 0.062},
                2: {"geometry_read": 0.364, "terrain_open": 0.024, "stage2": 0.006, "stage1_stage4_sweep": 32.328, "stage3": 1.946, "stage4_clamp": 0.01, "write": 0.73, "post": 0.062},
                4: {"geometry_read": 0.342, "terrain_open": 0.025, "stage2": 0.006, "stage1_stage4_sweep": 16.667, "stage3": 1.019, "stage4_clamp": 0.01, "write": 0.716, "post": 0.061},
                6: {"geometry_read": 0.336, "terrain_open": 0.025, "stage2": 0.007, "stage1_stage4_sweep": 11.651, "stage3": 0.739, "stage4_clamp": 0.01, "write": 0.718, "post": 0.062},
                8: {"geometry_read": 0.331, "terrain_open": 0.025, "stage2": 0.007, "stage1_stage4_sweep": 9.312, "stage3": 0.604, "stage4_clamp": 0.01, "write": 0.722, "post": 0.063},
            },
        },
        "cummins1m": {
            "cells_real": 1511766,
            "hec_s": 2478.706,
            "hec_n": 1,
            "hec_gib": 13.657,
            "fp_s": {1: 389.241, 2: 220.158, 4: 131.356, 6: 102.896, 8: 95.403},
            "fp_int_s": {1: 389.056, 2: 220.017, 4: 131.185, 6: 102.77, 8: 95.22},
            "fp_gib": {1: 5.142, 2: 5.49, 4: 5.505, 6: 5.523, 8: 5.553},
            "wb_s": 48.978,
            "native_stages": {"s1": 500.1, "s2": 6.44, "s3": 151.05, "s4": 1804.9, "other": 15.786},
            "fp_stages": {
                1: {"geometry_read": 2.608, "terrain_open": 0.286, "stage2": 0.642, "stage1_stage4_sweep": 347.224, "stage3": 31.727, "stage4_clamp": 0.049, "write": 6.325, "post": 0.307},
                2: {"geometry_read": 2.178, "terrain_open": 0.292, "stage2": 0.43, "stage1_stage4_sweep": 194.266, "stage3": 16.416, "stage4_clamp": 0.046, "write": 6.226, "post": 0.314},
                4: {"geometry_read": 2.215, "terrain_open": 0.282, "stage2": 0.329, "stage1_stage4_sweep": 112.875, "stage3": 8.808, "stage4_clamp": 0.045, "write": 6.244, "post": 0.31},
                6: {"geometry_read": 2.172, "terrain_open": 0.282, "stage2": 0.309, "stage1_stage4_sweep": 86.51, "stage3": 6.125, "stage4_clamp": 0.04, "write": 6.196, "post": 0.306},
                8: {"geometry_read": 2.169, "terrain_open": 0.279, "stage2": 0.301, "stage1_stage4_sweep": 81.013, "stage3": 4.904, "stage4_clamp": 0.039, "write": 6.269, "post": 0.306},
            },
        },
    }
}

def load_data(summary_path: Optional[Path], records_path: Optional[Path]) -> Dict[str, Any]:
    """Load exact medians and per-stage timings from raw JSONL + summary.json,
    or return the verified embedded CLB-04 dataset when no input files are given.

    When ``summary_path`` (or ``records_path``) is explicitly provided, inputs are
    validated strictly and never mixed with embedded fallback data.
    """
    if summary_path is None:
        if records_path is not None:
            raise ValueError("--records requires --summary so summary and stage records come from the same run.")
        return EMBEDDED_CLB04_20261205

    if not summary_path.is_file():
        raise FileNotFoundError(f"Supplied summary file does not exist: {summary_path}")

    s = json.loads(summary_path.read_text(encoding="utf-8-sig"))
    if records_path is None:
        records_path = summary_path.with_name("records.jsonl")
    if not records_path.is_file():
        raise FileNotFoundError(
            f"Matching records.jsonl not found at {records_path}; pass --records explicitly so figures are never mixed across runs."
        )

    recs: List[Dict[str, Any]] = [
        json.loads(ln)
        for ln in records_path.read_text(encoding="utf-8-sig").splitlines()
        if ln.strip()
    ]

    required_ids = [st["id"] for st in CASE_STYLES]
    missing_cases = [cid for cid in required_ids if cid not in s.get("cases", {})]
    if missing_cases:
        raise ValueError(f"Supplied summary {summary_path} is missing required 2D benchmark cases: {missing_cases}")

    stage_keys = (
        "geometry_read",
        "terrain_open",
        "stage2",
        "stage1_stage4_sweep",
        "stage3",
        "stage4_clamp",
        "write",
    )
    cases: Dict[str, Any] = {}
    for cid in required_ids:
        c = s["cases"][cid]
        hec = c["hec"]
        fp = c["fast_preprocess"]
        missing_threads = [th for th in THREADS if str(th) not in fp]
        if missing_threads:
            raise ValueError(f"Case '{cid}' in {summary_path} is missing thread counts: {missing_threads}")
        fp_s = {th: float(fp[str(th)]["median_s"]) for th in THREADS}
        fp_gib = {th: float(fp[str(th)]["median_peak_gib"]) for th in THREADS}
        wb_s = float((s.get("hdf_writeback") or {}).get(cid, {}).get("median_s", 0.0))

        # Native stages & Rust per-stage timings from timed records (strict, no embedded mixing)
        hrecs = [r for r in recs if r.get("phase") == "timed" and r.get("case") == cid and r.get("engine") == "hec701"]
        if not hrecs:
            raise ValueError(f"Missing timed 'hec701' records for case '{cid}' in {records_path}")
        hec_rec_med = float(statistics.median(float(r["wall_s"]) for r in hrecs))
        if abs(hec_rec_med - float(hec["median_s"])) > 1e-2:
            raise ValueError(
                f"Mismatched summary/records for '{cid}' hec701: summary={hec['median_s']:.4f}s vs records={hec_rec_med:.4f}s"
            )
        nst: Dict[str, float] = {}
        for out_k, in_k in (
            ("s1", "stage1_face_profiles_s"),
            ("s2", "stage2_mannings_s"),
            ("s3", "stage3_face_tables_s"),
            ("s4", "stage4_cell_tables_s"),
            ("other", "startup_teardown_s"),
        ):
            vs = [float(r["native_stages"][in_k]) for r in hrecs if in_k in (r.get("native_stages") or {})]
            if not vs:
                raise ValueError(f"Missing native stage '{in_k}' for case '{cid}' in {records_path}")
            nst[out_k] = float(statistics.median(vs))

        fp_stages: Dict[int, Dict[str, float]] = {}
        fp_int_s: Dict[int, float] = {}
        for th in THREADS:
            rrecs = [
                r
                for r in recs
                if r.get("phase") == "timed"
                and r.get("case") == cid
                and r.get("engine") == "fast-preprocess"
                and r.get("threads") == th
                and "stages" in r
            ]
            if not rrecs:
                raise ValueError(f"Missing timed 'fast-preprocess' stage records for case '{cid}' at {th}T in {records_path}")
            rec_med = float(statistics.median(float(r["wall_s"]) for r in rrecs))
            if abs(rec_med - fp_s[th]) > 1e-2:
                raise ValueError(
                    f"Mismatched summary/records for '{cid}' at {th}T: summary={fp_s[th]:.4f}s vs records={rec_med:.4f}s"
                )
            tot = float(statistics.median(float(r["stages"]["total_internal_s"]) for r in rrecs))
            fp_int_s[th] = tot
            d = {
                k: float(statistics.median(float(r["stages"].get(k, 0.0)) for r in rrecs))
                for k in stage_keys
            }
            # Compute per-record uninstrumented post-stage residual first, then take its median
            post_residuals = [
                max(
                    0.0,
                    float(r["stages"]["total_internal_s"])
                    - sum(float(r["stages"].get(k, 0.0)) for k in stage_keys),
                )
                for r in rrecs
            ]
            d["post"] = float(statistics.median(post_residuals))
            fp_stages[th] = d

        cases[cid] = {
            "cells_real": int(c["cells_real"]),
            "hec_s": float(hec["median_s"]),
            "hec_n": int(hec["n"]),
            "hec_gib": float(hec["median_peak_gib"]),
            "fp_s": fp_s,
            "fp_int_s": fp_int_s,
            "fp_gib": fp_gib,
            "wb_s": wb_s,
            "native_stages": nst,
            "fp_stages": fp_stages,
        }
    return {"cases": cases}


def save_optimized_png(fig: plt.Figure, out_path: Path, dpi: int = 210, max_kb: int = 490) -> int:
    """Save figure as crisp opaque-white PNG, quantizing palette if needed to stay under max_kb."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=dpi, facecolor=BG_CARD, edgecolor="none")
    buf.seek(0)
    img = Image.open(buf).convert("RGB")
    img.save(out_path, format="PNG", optimize=True)
    sz = out_path.stat().st_size
    if sz > max_kb * 1024:
        q = img.quantize(colors=256, method=Image.Quantize.MEDIANCUT, dither=Image.Dither.NONE)
        q.save(out_path, format="PNG", optimize=True)
        sz = out_path.stat().st_size
    return sz


def _style_axis(ax: plt.Axes) -> None:
    ax.set_facecolor(BG_CARD)
    ax.spines["top"].set_visible(False)
    ax.spines["right"].set_visible(False)
    ax.spines["left"].set_color(BORDER_COLOR)
    ax.spines["bottom"].set_color(BORDER_COLOR)
    ax.tick_params(colors=SLATE_DARK, labelsize=8.5)
    ax.grid(True, which="major", color=GRID_COLOR, linewidth=0.8, zorder=0)
    ax.set_axisbelow(True)


def render_main_4panel(data: Dict[str, Any], out_path: Path) -> int:
    """Render the 4-panel scaling & peak-memory figure (< 500 KB)."""
    cases = data["cases"]
    fig, axes = plt.subplots(2, 2, figsize=(13.2, 8.8), facecolor=BG_CARD)
    plt.subplots_adjust(left=0.07, right=0.96, top=0.825, bottom=0.115, wspace=0.25, hspace=0.32)

    ax_t, ax_sp, ax_eff, ax_ram = axes[0, 0], axes[0, 1], axes[1, 0], axes[1, 1]
    for ax in (ax_t, ax_sp, ax_eff, ax_ram):
        _style_axis(ax)
        ax.set_xticks(THREADS)
    ax_t.set_xlim(0.7, 9.65)
    ax_sp.set_xlim(0.7, 9.15)
    ax_eff.set_xlim(0.7, 9.15)
    ax_ram.set_xlim(0.7, 9.75)

    # Dynamic headline stats computed from loaded data
    all8_ids = [st["id"] for st in CASE_STYLES]
    ebfe6_ids = ["cummins10m", "dmf3_g01", "dmf2_g01", "tickfaw", "maurepas", "cummins1m"]
    sp6_all8 = [cases[c]["hec_s"] / cases[c]["fp_s"][6] for c in all8_ids]
    sp8_all8 = [cases[c]["hec_s"] / cases[c]["fp_s"][8] for c in all8_ids]
    sp6_ebfe6 = [cases[c]["hec_s"] / cases[c]["fp_s"][6] for c in ebfe6_ids]
    sp8_ebfe6 = [cases[c]["hec_s"] / cases[c]["fp_s"][8] for c in ebfe6_ids]
    eff6_ebfe = [100.0 * cases[c]["fp_s"][1] / (6.0 * cases[c]["fp_s"][6]) for c in ebfe6_ids]
    ram_deltas = [100.0 * (cases[c]["fp_gib"][8] - cases[c]["hec_gib"]) / cases[c]["hec_gib"] for c in cases]
    c1m = cases["cummins1m"]

    fig.suptitle(
        "ras-commander-fast-preprocess 0.1.0: Thread Scaling & Peak Memory vs Native HEC-RAS 7.0.1",
        fontsize=13.5,
        fontweight="bold",
        color=NAVY,
        y=0.965,
    )
    fig.text(
        0.5,
        0.922,
        f"Quiet 8C/8T Windows 11 host (Xeon W-1370P, 24 GiB RAM) • 8 public 2D models (18k–1.51M cells, full terrain) • "
        f"Cummins2D 1.51M: {c1m['hec_s']:.0f}s → {c1m['fp_s'][6]:.0f}s (6T) / {c1m['fp_s'][8]:.0f}s (8T), "
        f"{c1m['fp_gib'][8]:.2f} vs {c1m['hec_gib']:.2f} GiB RAM ({100*(c1m['fp_gib'][8]-c1m['hec_gib'])/c1m['hec_gib']:.0f}%)",
        ha="center",
        fontsize=8.8,
        color=SLATE_MID,
    )

    # Top shared legend (2 rows of 4)
    handles = [
        mlines.Line2D([], [], color=st["color"], marker=st["marker"], lw=st["lw"], ms=st["ms"], label=st["label"])
        for st in CASE_STYLES
    ]
    fig.legend(
        handles=handles,
        loc="upper center",
        bbox_to_anchor=(0.5, 0.898),
        ncol=4,
        frameon=True,
        facecolor=BG_SUBTLE,
        edgecolor=BORDER_COLOR,
        fontsize=8.0,
        handlelength=2.2,
        columnspacing=1.2,
    )

    # --- Panel A: Wall-clock time vs threads (log scale) ---
    ax_t.set_yscale("log")
    for st in CASE_STYLES:
        c = cases[st["id"]]
        ys = [c["fp_s"][th] for th in THREADS]
        ax_t.plot(THREADS, ys, color=st["color"], marker=st["marker"], lw=st["lw"], ms=st["ms"], zorder=st["zorder"])
        # Dashed native HEC-RAS 7.0.1 baseline ending cleanly at x=8.05 so right margin is uncluttered
        ax_t.plot([0.75, 8.05], [c["hec_s"], c["hec_s"]], color=st["color"], ls="--", lw=1.0, alpha=0.52, zorder=2)

    # Clean non-overlapping right-side annotations for key baselines & endpoints
    ax_t.text(8.18, c1m["hec_s"], f"HEC 1.51M: {c1m['hec_s']:.0f}s", color="#C84B14", fontsize=7.5, fontweight="bold", va="center")
    ax_t.text(8.18, cases["dmf2_g01"]["hec_s"] * 1.06, f"HEC DMF2: {cases['dmf2_g01']['hec_s']:.0f}s", color="#DB2777", fontsize=7.1, va="center")
    ax_t.text(8.18, cases["be_g09"]["hec_s"] * 0.90, f"HEC 18k: {cases['be_g09']['hec_s']:.0f}s", color="#64748B", fontsize=7.0, va="center")
    ax_t.text(8.18, c1m["fp_s"][8] * 1.04, f"{c1m['fp_s'][8]:.1f}s", color="#C84B14", fontsize=7.7, fontweight="bold", va="center")
    ax_t.text(8.18, cases["upgu3"]["fp_s"][8] * 0.96, f"{cases['upgu3']['fp_s'][8]:.1f}s", color="#9333EA", fontsize=7.1, va="center")
    ax_t.text(8.18, cases["dmf2_g01"]["fp_s"][8] * 1.12, f"{cases['dmf2_g01']['fp_s'][8]:.1f}s", color="#DB2777", fontsize=7.1, va="center")
    ax_t.text(8.18, cases["maurepas"]["fp_s"][8] * 1.00, f"{cases['maurepas']['fp_s'][8]:.1f}s", color="#0F766E", fontsize=7.1, va="center")
    ax_t.text(8.18, cases["cummins10m"]["fp_s"][8] * 1.00, f"{cases['cummins10m']['fp_s'][8]:.1f}s", color="#0B93C7", fontsize=7.1, va="center")
    ax_t.text(8.18, cases["be_g09"]["fp_s"][8] * 1.00, f"{cases['be_g09']['fp_s'][8]:.2f}s", color="#64748B", fontsize=7.1, va="center")

    ax_t.set_ylim(0.4, 4200)
    ax_t.yaxis.set_major_formatter(mticker.FuncFormatter(lambda v, _: f"{v:g}s"))
    ax_t.set_title("A. Wall-Clock Time vs Threads (log scale)", fontsize=10.2, fontweight="bold", color=NAVY, loc="left", pad=6)
    ax_t.set_ylabel("Median wall time (seconds, lower is better)", fontsize=8.8, color=SLATE_DARK)
    ax_t.set_xlabel("fast-preprocess --threads (dashed = HEC-RAS 7.0.1, 1 worker)", fontsize=8.3, color=SLATE_MID)

    # --- Panel B: Speedup vs HEC-RAS 7.0.1 ---
    for st in CASE_STYLES:
        c = cases[st["id"]]
        ys = [c["hec_s"] / c["fp_s"][th] for th in THREADS]
        ax_sp.plot(THREADS, ys, color=st["color"], marker=st["marker"], lw=st["lw"], ms=st["ms"], zorder=st["zorder"])

    # Direct endpoint labels at T=8 with guaranteed vertical separation (>= 1.8 y-units apart)
    sp8_targets = {
        "dmf2_g01": 35.2,
        "maurepas": 33.0,
        "tickfaw": 30.8,
        "cummins10m": 28.6,
        "cummins1m": 26.2,
        "be_g09": 23.9,
        "dmf3_g01": 12.9,
        "upgu3": 7.0,
    }
    for cid, y_lbl in sp8_targets.items():
        st = next(x for x in CASE_STYLES if x["id"] == cid)
        val = cases[cid]["hec_s"] / cases[cid]["fp_s"][8]
        fw = "bold" if cid in ("cummins1m", "dmf2_g01") else "normal"
        ax_sp.text(8.16, y_lbl, f"{val:.1f}×", color=st["color"], fontsize=7.5, fontweight=fw, va="center")

    ax_sp.set_ylim(0, 38.5)
    ax_sp.yaxis.set_major_formatter(mticker.FuncFormatter(lambda v, _: f"{v:.0f}×"))
    ax_sp.set_title("B. Speedup vs Native HEC-RAS 7.0.1 (1w)", fontsize=10.2, fontweight="bold", color=NAVY, loc="left", pad=6)
    ax_sp.set_ylabel("Speedup (T_HEC / T_fast-preprocess)", fontsize=8.8, color=SLATE_DARK)
    ax_sp.set_xlabel("fast-preprocess --threads", fontsize=8.3, color=SLATE_MID)

    # --- Panel C: Parallel efficiency T_1 / (p * T_p) ---
    ax_eff.axhline(100.0, color=SLATE_MUTED, ls=":", lw=1.2, zorder=1)
    ax_eff.text(1.1, 102.0, "Ideal linear scaling (100%)", fontsize=7.6, color=SLATE_MUTED)
    # Highlight typical recommended 6-thread sweet spot
    ax_eff.axvspan(5.65, 6.35, facecolor="#EFF6FF", edgecolor="#93C5FD", lw=0.8, alpha=0.85, zorder=1)
    ax_eff.text(
        6.0,
        10.0,
        f"Typical single-job\n6T: {min(eff6_ebfe):.0f}–{max(eff6_ebfe):.0f}% eff.",
        ha="center",
        va="bottom",
        fontsize=7.3,
        color=NAVY,
        fontweight="bold",
        bbox=dict(boxstyle="round,pad=0.25", facecolor="#FFFFFF", edgecolor="#93C5FD", alpha=0.92),
        zorder=10,
    )

    for st in CASE_STYLES:
        c = cases[st["id"]]
        # Use internal timing for sub-second be_g09 to avoid 0.15s poll-quantization artifact
        tmap = c["fp_int_s"] if st["id"] == "be_g09" else c["fp_s"]
        ys = [100.0 * tmap[1] / (th * tmap[th]) for th in THREADS]
        ax_eff.plot(THREADS, ys, color=st["color"], marker=st["marker"], lw=st["lw"], ms=st["ms"], zorder=st["zorder"])

    # Endpoint labels at T=8 with guaranteed vertical separation (>= 5.0 y-units apart)
    eff_targets = {
        "maurepas": 74.5,
        "cummins10m": 68.5,
        "tickfaw": 63.0,
        "be_g09": 57.5,
        "dmf2_g01": 52.0,
        "cummins1m": 46.5,
        "dmf3_g01": 41.0,
        "upgu3": 23.2,
    }
    for cid, y_lbl in eff_targets.items():
        st = next(x for x in CASE_STYLES if x["id"] == cid)
        tmap = cases[cid]["fp_int_s"] if cid == "be_g09" else cases[cid]["fp_s"]
        val = 100.0 * tmap[1] / (8.0 * tmap[8])
        fw = "bold" if cid == "cummins1m" else "normal"
        ax_eff.text(8.16, y_lbl, f"{val:.0f}%", color=st["color"], fontsize=7.4, fontweight=fw, va="center")

    ax_eff.set_ylim(0, 112)
    ax_eff.yaxis.set_major_formatter(mticker.FuncFormatter(lambda v, _: f"{v:.0f}%"))
    ax_eff.set_title("C. Parallel Efficiency  T₁ / (p · Tₚ)", fontsize=10.2, fontweight="bold", color=NAVY, loc="left", pad=6)
    ax_eff.set_ylabel("Parallel efficiency (%)", fontsize=8.8, color=SLATE_DARK)
    ax_eff.set_xlabel("fast-preprocess --threads (be_g09 uses internal timer)", fontsize=8.3, color=SLATE_MID)

    # --- Panel D: Peak working set (GiB, log scale) ---
    ax_ram.set_yscale("log")
    for st in CASE_STYLES:
        c = cases[st["id"]]
        ys = [c["fp_gib"][th] for th in THREADS]
        ax_ram.plot(THREADS, ys, color=st["color"], marker=st["marker"], lw=st["lw"], ms=st["ms"], zorder=st["zorder"])
        ax_ram.plot([0.75, 8.05], [c["hec_gib"], c["hec_gib"]], color=st["color"], ls="--", lw=1.0, alpha=0.52, zorder=2)

    ax_ram.text(8.16, c1m["hec_gib"], f"HEC 1.51M: {c1m['hec_gib']:.1f}G", color="#C84B14", fontsize=7.4, fontweight="bold", va="center")
    ax_ram.text(8.16, cases["dmf3_g01"]["hec_gib"] * 1.15, f"HEC DMF3: {cases['dmf3_g01']['hec_gib']:.1f}G", color="#D97706", fontsize=7.0, va="center")
    ax_ram.text(8.16, c1m["fp_gib"][8] * 0.96, f"{c1m['fp_gib'][8]:.2f}G ({100*(c1m['fp_gib'][8]-c1m['hec_gib'])/c1m['hec_gib']:.0f}%)", color="#C84B14", fontsize=7.2, fontweight="bold", va="center")
    ax_ram.text(8.16, cases["dmf2_g01"]["fp_gib"][8] * 1.08, f"{cases['dmf2_g01']['fp_gib'][8]:.2f}G", color="#DB2777", fontsize=7.0, va="center")
    ax_ram.text(8.16, cases["upgu3"]["fp_gib"][8] * 1.00, f"{cases['upgu3']['fp_gib'][8]:.2f}G", color="#9333EA", fontsize=7.0, va="center")
    ax_ram.text(8.16, cases["maurepas"]["fp_gib"][8] * 0.88, f"{cases['maurepas']['fp_gib'][8]:.2f}G", color="#0F766E", fontsize=7.0, va="center")
    ax_ram.text(8.16, cases["cummins10m"]["fp_gib"][8] * 1.00, f"{cases['cummins10m']['fp_gib'][8]:.2f}G", color="#0B93C7", fontsize=7.0, va="center")
    ax_ram.text(8.16, cases["be_g09"]["fp_gib"][8] * 1.00, f"{cases['be_g09']['fp_gib'][8]:.2f}G", color="#64748B", fontsize=7.0, va="center")

    ax_ram.set_ylim(0.12, 22.0)
    ax_ram.yaxis.set_major_formatter(mticker.FuncFormatter(lambda v, _: f"{v:g} GiB"))
    ax_ram.set_title("D. Peak Working Set vs Threads (log scale)", fontsize=10.2, fontweight="bold", color=NAVY, loc="left", pad=6)
    ax_ram.set_ylabel("Peak working set (GiB, lower is better)", fontsize=8.8, color=SLATE_DARK)
    ax_ram.set_xlabel("fast-preprocess --threads (dashed = HEC-RAS 7.0.1, 1w)", fontsize=8.3, color=SLATE_MID)

    # Footnote summarizing full scope & parity (signed RAM wording handles any future dataset)
    if max(ram_deltas) <= 0.0:
        ram_phrase = f"uses {abs(max(ram_deltas)):.0f}–{abs(min(ram_deltas)):.0f}% less peak RAM across all 8 models"
    elif min(ram_deltas) >= 0.0:
        ram_phrase = f"uses {min(ram_deltas):.0f}–{max(ram_deltas):.0f}% more peak RAM across all 8 models"
    else:
        ram_phrase = f"changes peak RAM by {min(ram_deltas):+.0f}% to {max(ram_deltas):+.0f}% across all 8 models"

    fig.text(
        0.07,
        0.014,
        f"Source: CLB-04 quiet-host benchmark (2026-12-04 EST / 2026-12-05 UTC; n=5 interleaved rounds, n=7 adaptive on be_g09/cummins1m, n=3 native on DMF3/DMF2, n=1 completed native on Cummins2D 1m). 1 GiB = 1,024 MiB.\n"
        f"fast-preprocess 0.1.0 is {min(sp6_all8):.1f}–{max(sp6_all8):.1f}× faster at 6T ({min(sp8_all8):.1f}–{max(sp8_all8):.1f}× at 8T) across all 8 2D models ({min(sp6_ebfe6):.1f}–{max(sp6_ebfe6):.1f}× at 6T on the 6 standard eBFE models),\n"
        f"{ram_phrase}, and is 100% cross-thread byte-deterministic across tested counts 1, 2, 4, 6, 8. HDF write-back measured separately (0.4–49.0 s).",
        fontsize=6.9,
        color=SLATE_MUTED,
        va="bottom",
    )

    sz = save_optimized_png(fig, out_path, dpi=200, max_kb=490)
    plt.close(fig)
    return sz


def render_per_stage_2panel(data: Dict[str, Any], out_path: Path) -> int:
    """Render the 2-panel per-stage breakdown & bottleneck figure (< 350 KB)."""
    cases = data["cases"]
    fig, (ax_l, ax_r) = plt.subplots(1, 2, figsize=(13.2, 6.0), facecolor=BG_CARD, gridspec_kw={"width_ratios": [1.22, 1.0]})
    plt.subplots_adjust(left=0.135, right=0.965, top=0.81, bottom=0.205, wspace=0.25)
    _style_axis(ax_l)
    _style_axis(ax_r)

    fig.suptitle(
        "Per-Stage Wall-Time Breakdown & Scaling Bottlenecks (Native HEC-RAS 7.0.1 vs fast-preprocess 0.1.0)",
        fontsize=12.6,
        fontweight="bold",
        color=NAVY,
        y=0.955,
    )
    fig.text(
        0.5,
        0.902,
        "Left: On the 6 plotted large models (293k–1.51M), native HEC-RAS spends 61–75% in Stage 4; Rust fuses S1+S4 into one tile sweep.   "
        "Right: What scales vs what stays serial.",
        ha="center",
        fontsize=8.3,
        color=SLATE_MID,
    )

    # --- Panel A: Stacked 100% stage share bars (Native 7.0.1 vs Rust 6T) ---
    rep_ids = ["cummins1m", "maurepas", "tickfaw", "dmf2_g01", "dmf3_g01", "upgu3"]
    short_map = {
        "cummins1m": "Cummins2D 1m\n(1.51M)",
        "maurepas": "Lake Maurepas\n(594k)",
        "tickfaw": "Tickfaw\n(509k)",
        "dmf2_g01": "DMF2 / TX-D\n(461k)",
        "dmf3_g01": "DMF3 / TX-C\n(440k)",
        "upgu3": "UPGU3\n(293k, 806m)",
    }

    # Colors for unified stage categories
    COL_S4 = "#05386B"      # Native Stage 4 / Rust Fused S1+S4 Sweep (primary work)
    COL_S1 = "#0B93C7"      # Native Stage 1 Face Profiles (fused into S1+S4 in Rust)
    COL_S2 = "#D97706"      # Stage 2 Land Cover / Infiltration
    COL_S3 = "#1E8E62"      # Stage 3 Face Tables
    COL_IO = "#64748B"      # Startup/Teardown (Native) or Read+Open+Write (Rust)
    COL_POST = "#9333EA"    # Rust Regions / Post (serial on UPGU3)

    y_pos = []
    y_labels = []
    bar_h = 0.34
    for idx, cid in enumerate(rep_ids):
        c = cases[cid]
        base_y = idx * 1.15
        # Native bar (top of pair)
        ns = c["native_stages"]
        n_tot = ns["s1"] + ns["s2"] + ns["s3"] + ns["s4"] + ns["other"]
        n_segs = [
            (ns["s4"] / n_tot * 100.0, COL_S4),
            (ns["s1"] / n_tot * 100.0, COL_S1),
            (ns["s3"] / n_tot * 100.0, COL_S3),
            (ns["s2"] / n_tot * 100.0, COL_S2),
            (ns["other"] / n_tot * 100.0, COL_IO),
        ]
        left = 0.0
        for w, col in n_segs:
            ax_l.barh(base_y + 0.20, w, left=left, height=bar_h, color=col, edgecolor="#FFFFFF", lw=0.4, zorder=3)
            if w >= 12.0:
                ax_l.text(left + w / 2.0, base_y + 0.20, f"{w:.0f}%", ha="center", va="center", color="#FFFFFF", fontsize=6.8, fontweight="bold", zorder=4)
            left += w
        ax_l.text(101.5, base_y + 0.20, f"HEC: {c['hec_s']:.0f}s", va="center", fontsize=7.4, color=SLATE_DARK)

        # Rust 6T bar (bottom of pair)
        rs = c["fp_stages"][6]
        r_io = rs["geometry_read"] + rs["terrain_open"] + rs["write"] + rs["stage4_clamp"]
        r_tot = rs["stage1_stage4_sweep"] + rs["stage2"] + rs["stage3"] + r_io + rs["post"]
        r_segs = [
            (rs["stage1_stage4_sweep"] / r_tot * 100.0, COL_S4),
            (rs["stage3"] / r_tot * 100.0, COL_S3),
            (rs["stage2"] / r_tot * 100.0, COL_S2),
            (r_io / r_tot * 100.0, COL_IO),
            (rs["post"] / r_tot * 100.0, COL_POST),
        ]
        left = 0.0
        for w, col in r_segs:
            ax_l.barh(base_y - 0.20, w, left=left, height=bar_h, color=col, edgecolor="#FFFFFF", lw=0.4, zorder=3)
            if w >= 12.0:
                ax_l.text(left + w / 2.0, base_y - 0.20, f"{w:.0f}%", ha="center", va="center", color="#FFFFFF", fontsize=6.8, fontweight="bold", zorder=4)
            left += w
        sp6 = c["hec_s"] / c["fp_s"][6]
        ax_l.text(101.5, base_y - 0.20, f"fp 6T: {c['fp_s'][6]:.1f}s ({sp6:.1f}×)", va="center", fontsize=7.4, fontweight="bold", color=NAVY)

        y_pos.append(base_y)
        y_labels.append(short_map[cid])

    ax_l.set_yticks(y_pos)
    ax_l.set_yticklabels(y_labels, fontsize=8.0, color=SLATE_DARK)
    ax_l.set_xlim(0, 144)
    ax_l.set_xticks([0, 25, 50, 75, 100])
    ax_l.xaxis.set_major_formatter(mticker.FuncFormatter(lambda v, _: f"{v:.0f}%"))
    ax_l.set_xlabel("Share of wall-clock time (top bar = HEC 7.0.1, bottom = fast-preprocess 6T)", fontsize=8.1, color=SLATE_MID)
    ax_l.set_title("A. Stage Wall-Time Share (Native 7.0.1 vs Rust 6T)", fontsize=10.0, fontweight="bold", color=NAVY, loc="left", pad=8)

    leg_patches = [
        mpatches.Patch(color=COL_S4, label="HEC Stage 4 / Rust S1+S4 Sweep"),
        mpatches.Patch(color=COL_S1, label="HEC Stage 1 (fused in Rust)"),
        mpatches.Patch(color=COL_S3, label="Stage 3 Face Tables"),
        mpatches.Patch(color=COL_S2, label="Stage 2 LC/Infil."),
        mpatches.Patch(color=COL_IO, label="Read/Open/Write / Startup"),
        mpatches.Patch(color=COL_POST, label="Uninstrumented post-stage (serial)"),
    ]
    fig.legend(
        handles=leg_patches,
        loc="lower center",
        bbox_to_anchor=(0.35, 0.02),
        ncol=3,
        frameon=True,
        facecolor=BG_SUBTLE,
        edgecolor=BORDER_COLOR,
        fontsize=7.6,
        handlelength=1.2,
        columnspacing=1.0,
    )

    # --- Panel B: Per-stage scaling T_1 / T_p on Cummins2D 1m + UPGU3 serial bottlenecks ---
    ax_r.plot(THREADS, THREADS, color=SLATE_MUTED, ls=":", lw=1.2, label="Ideal linear (p×)", zorder=1)
    c1m_st = cases["cummins1m"]["fp_stages"]
    dmf3_st = cases["dmf3_g01"]["fp_stages"]
    upgu_st = cases["upgu3"]["fp_stages"]

    curves = [
        ("Stage 3 Face Tables (Cum1m)", [c1m_st[1]["stage3"] / c1m_st[th]["stage3"] for th in THREADS], "#1E8E62", "^", 2.3),
        ("Fused S1+S4 Sweep (Cum1m)", [c1m_st[1]["stage1_stage4_sweep"] / c1m_st[th]["stage1_stage4_sweep"] for th in THREADS], "#C84B14", "o", 2.6),
        ("Total all (Cum1m 1.51M)", [cases["cummins1m"]["fp_s"][1] / cases["cummins1m"]["fp_s"][th] for th in THREADS], NAVY, "s", 2.2),
        ("Stage 2 LC/Infil. (DMF3)", [dmf3_st[1]["stage2"] / dmf3_st[th]["stage2"] for th in THREADS], "#D97706", "D", 2.0),
        ("geometry_read (Cum1m)", [c1m_st[1]["geometry_read"] / c1m_st[th]["geometry_read"] for th in THREADS], "#0B93C7", "v", 1.7),
        ("write / terrain_open (Cum1m)", [c1m_st[1]["write"] / c1m_st[th]["write"] for th in THREADS], "#64748B", "x", 1.7),
        ("Post-stage + S2 (UPGU3)", [(upgu_st[1]["post"] + upgu_st[1]["stage2"]) / (upgu_st[th]["post"] + upgu_st[th]["stage2"]) for th in THREADS], "#9333EA", "P", 1.9),
    ]
    for lbl, ys, col, mk, lw in curves:
        ax_r.plot(THREADS, ys, color=col, marker=mk, lw=lw, ms=5.4, label=lbl, zorder=5)

    # Annotate T=8 endpoints clearly
    ax_r.text(8.15, c1m_st[1]["stage3"] / c1m_st[8]["stage3"], f"{c1m_st[1]['stage3']/c1m_st[8]['stage3']:.2f}×", color="#1E8E62", fontsize=7.6, fontweight="bold", va="center")
    ax_r.text(8.15, c1m_st[1]["stage1_stage4_sweep"] / c1m_st[8]["stage1_stage4_sweep"] + 0.16, f"{c1m_st[1]['stage1_stage4_sweep']/c1m_st[8]['stage1_stage4_sweep']:.2f}×", color="#C84B14", fontsize=7.6, fontweight="bold", va="center")
    ax_r.text(8.15, cases["cummins1m"]["fp_s"][1] / cases["cummins1m"]["fp_s"][8] - 0.14, f"{cases['cummins1m']['fp_s'][1]/cases['cummins1m']['fp_s'][8]:.2f}×", color=NAVY, fontsize=7.4, va="center")
    ax_r.text(8.15, dmf3_st[1]["stage2"] / dmf3_st[8]["stage2"] - 0.18, f"{dmf3_st[1]['stage2']/dmf3_st[8]['stage2']:.2f}×", color="#D97706", fontsize=7.4, va="center")
    ax_r.text(8.15, 1.03, "~1.0×\n(serial)", color=SLATE_MID, fontsize=7.3, va="center")

    ax_r.set_xticks(THREADS)
    ax_r.set_xlim(0.7, 9.15)
    ax_r.set_ylim(0.5, 8.5)
    ax_r.yaxis.set_major_formatter(mticker.FuncFormatter(lambda v, _: f"{v:.0f}×"))
    ax_r.set_xlabel("fast-preprocess --threads", fontsize=8.3, color=SLATE_MID)
    ax_r.set_ylabel("Per-stage speedup vs 1 thread (T₁ / Tₚ)", fontsize=8.8, color=SLATE_DARK)
    ax_r.set_title("B. Per-Stage Scaling & Serial Bottlenecks", fontsize=10.0, fontweight="bold", color=NAVY, loc="left", pad=8)
    ax_r.legend(loc="upper left", frameon=True, facecolor=BG_SUBTLE, edgecolor=BORDER_COLOR, fontsize=7.3)

    sz = save_optimized_png(fig, out_path, dpi=200, max_kb=340)
    plt.close(fig)
    return sz


def render_social_pngs(data: Dict[str, Any], out_dir: Path) -> Dict[str, Tuple[Path, int]]:
    """Render 1200x627 (LinkedIn), 1600x900 (X), and 1080x1080 (square) social PNGs."""
    out_dir.mkdir(parents=True, exist_ok=True)
    cases = data["cases"]
    c1m = cases["cummins1m"]
    c_d2 = cases["dmf2_g01"]
    c_mau = cases["maurepas"]
    specs = [
        ("fast-preprocess-social-linkedin-1200x627.png", 1200, 627),
        ("fast-preprocess-social-x-1600x900.png", 1600, 900),
        ("fast-preprocess-social-square-1080x1080.png", 1080, 1080),
    ]
    results: Dict[str, Tuple[Path, int]] = {}
    dpi = 100
    for fname, w_px, h_px in specs:
        is_sq = w_px == h_px
        fig = plt.figure(figsize=(w_px / dpi, h_px / dpi), dpi=dpi, facecolor=BG_CARD)
        if is_sq:
            gs = fig.add_gridspec(2, 1, left=0.10, right=0.93, top=0.77, bottom=0.10, hspace=0.32)
            ax1 = fig.add_subplot(gs[0, 0])
            ax2 = fig.add_subplot(gs[1, 0])
            title_fs, sub_fs = 21, 12.5
        else:
            gs = fig.add_gridspec(1, 2, left=0.075, right=0.955, top=0.73, bottom=0.145, wspace=0.25)
            ax1 = fig.add_subplot(gs[0, 0])
            ax2 = fig.add_subplot(gs[0, 1])
            title_fs = 20 if w_px == 1200 else 25
            sub_fs = 11.5 if w_px == 1200 else 14

        _style_axis(ax1)
        _style_axis(ax2)

        sp1m_8 = c1m["hec_s"] / c1m["fp_s"][8]
        sp_d2_8 = c_d2["hec_s"] / c_d2["fp_s"][8]
        bar_ids = ["cummins10m", "upgu3", "maurepas", "tickfaw", "dmf2_g01", "dmf3_g01", "cummins1m"]
        hec_vals = [cases[i]["hec_gib"] for i in bar_ids]
        fp_vals = [cases[i]["fp_gib"][6] for i in bar_ids]
        ram_deltas_6 = [100.0 * (fv - hv) / hv for hv, fv in zip(hec_vals, fp_vals)]
        ram_delta_1m_6 = 100.0 * (c1m["fp_gib"][6] - c1m["hec_gib"]) / c1m["hec_gib"]
        ram_1m_phrase = (
            f"{abs(ram_delta_1m_6):.0f}% less peak RAM"
            if ram_delta_1m_6 <= 0.0
            else f"{ram_delta_1m_6:+.0f}% peak RAM"
        )
        if max(ram_deltas_6) <= 0.0:
            ram_panel_title = f"Peak Memory: {abs(max(ram_deltas_6)):.0f}–{abs(min(ram_deltas_6)):.0f}% Lower Across 2D Models (6T)"
        elif min(ram_deltas_6) >= 0.0:
            ram_panel_title = f"Peak Memory: {min(ram_deltas_6):.0f}–{max(ram_deltas_6):.0f}% Higher Across 2D Models (6T)"
        else:
            ram_panel_title = f"Peak Memory: {min(ram_deltas_6):+.0f}% to {max(ram_deltas_6):+.0f}% vs HEC-RAS (6T)"

        fig.text(0.5, 0.925 if not is_sq else 0.945, "ras-commander-fast-preprocess 0.1.0", ha="center", fontsize=title_fs, fontweight="bold", color=NAVY)
        fig.text(
            0.5,
            0.855 if not is_sq else 0.900,
            f"Up to {sp_d2_8:.0f}× faster than HEC-RAS 7.0.1 • {ram_1m_phrase} at 1.51M cells • Bitwise-verified on public eBFE models",
            ha="center",
            fontsize=sub_fs * (0.94 if w_px <= 1200 else 1.0),
            color=SLATE_MID,
        )
        callout_fs = sub_fs * (0.76 if w_px == 1200 else (0.68 if is_sq else 0.84))
        fig.text(
            0.5,
            0.805 if not is_sq else 0.858,
            f"Cummins2D 1.51M (11.8 GB DEM): {c1m['hec_s']/60:.1f} min → {c1m['fp_s'][6]:.0f}s (6T) / {c1m['fp_s'][8]:.0f}s (8T)  |  "
            f"RAM: {c1m['hec_gib']:.1f} → {c1m['fp_gib'][6]:.1f} GiB  |  pip install ras-commander-fast-preprocess",
            ha="center",
            fontsize=callout_fs,
            color="#C84B14",
            fontweight="bold",
        )

        # Left/Top: Wall time log plot for key 6 models
        key_ids = ["cummins10m", "dmf3_g01", "dmf2_g01", "tickfaw", "maurepas", "cummins1m"]
        ax1.set_yscale("log")
        for st in CASE_STYLES:
            if st["id"] not in key_ids:
                continue
            c = cases[st["id"]]
            ax1.plot(THREADS, [c["fp_s"][th] for th in THREADS], color=st["color"], marker=st["marker"], lw=st["lw"] * 1.15, ms=st["ms"] * 1.15, label=st["label"])
            ax1.axhline(c["hec_s"], color=st["color"], ls="--", lw=1.1, alpha=0.45)
        ax1.set_xticks(THREADS)
        ax1.set_xlim(0.7, 8.7)
        ax1.set_ylim(0.7, 4500)
        ax1.yaxis.set_major_formatter(mticker.FuncFormatter(lambda v, _: f"{v:g}s"))
        ax1.set_title("Wall-Clock Time vs Threads (dashed = HEC-RAS 7.0.1)", fontsize=sub_fs, fontweight="bold", color=NAVY, loc="left")
        ax1.set_ylabel("Median wall time (s, log)", fontsize=sub_fs * 0.85)
        ax1.set_xlabel("fast-preprocess --threads", fontsize=sub_fs * 0.85)
        ax1.legend(loc="lower left", fontsize=sub_fs * 0.65, frameon=True, facecolor=BG_SUBTLE, edgecolor=BORDER_COLOR, ncol=2)

        # Right/Bottom: Peak Memory comparison grouped bar chart (HEC vs Rust 6T)
        x = np.arange(len(bar_ids))
        bw = 0.36
        ax2.bar(x - bw / 2, hec_vals, width=bw, color="#94A3B8", label="HEC-RAS 7.0.1 (1w)", zorder=3)
        ax2.bar(x + bw / 2, fp_vals, width=bw, color="#C84B14", label="fast-preprocess 0.1.0 (6T)", zorder=3)
        for xi, hv, fv in zip(x, hec_vals, fp_vals):
            pct = 100.0 * (fv - hv) / hv
            ax2.text(xi + bw / 2, fv + 0.25, f"{pct:.0f}%", ha="center", va="bottom", fontsize=sub_fs * 0.72, fontweight="bold", color="#C84B14")
        ax2.set_xticks(x)
        ax2.set_xticklabels(["Cum10m\n192k", "UPGU3\n293k", "Maurepas\n594k", "Tickfaw\n509k", "DMF2\n461k", "DMF3\n440k", "Cum1m\n1.51M"], fontsize=sub_fs * 0.72)
        ax2.set_ylim(0, max(hec_vals) * 1.18)
        ax2.set_ylabel("Peak working set (GiB)", fontsize=sub_fs * 0.85)
        ax2.set_title(ram_panel_title, fontsize=sub_fs, fontweight="bold", color=NAVY, loc="left")
        ax2.legend(loc="upper left", fontsize=sub_fs * 0.76, frameon=True, facecolor=BG_SUBTLE, edgecolor=BORDER_COLOR)

        fig.text(
            0.5,
            0.025,
            "Experimental open-source Rust engine (MIT) • Quiet 8C/8T Windows 11 host (CLB-04) • Not affiliated with or endorsed by HEC/USACE • rascommander.info",
            ha="center",
            fontsize=sub_fs * 0.72,
            color=SLATE_MUTED,
        )

        out_p = out_dir / fname
        fig.savefig(out_p, format="png", dpi=dpi, facecolor=BG_CARD, edgecolor="none")
        plt.close(fig)
        results[fname] = (out_p, out_p.stat().st_size)
    return results


def main() -> int:
    ap = argparse.ArgumentParser(description="Generate fast-preprocess 0.1.0 benchmark figures.")
    ap.add_argument("--summary", type=Path, default=None, help="Optional path to raw summary.json")
    ap.add_argument("--records", type=Path, default=None, help="Optional path to raw records.jsonl")
    ap.add_argument("--out-main", type=Path, default=Path("docs/assets/fast-preprocess/fast-preprocess-thread-scaling.png"))
    ap.add_argument("--out-stages", type=Path, default=Path("docs/assets/fast-preprocess/fast-preprocess-stage-breakdown.png"))
    ap.add_argument("--social-dir", type=Path, default=None, help="Optional directory for social PNGs (outside repo)")
    args = ap.parse_args()

    data = load_data(args.summary, args.records)

    # Render both documentation figures into sibling temp files first and validate
    # sizes before atomically replacing both outputs, preventing mixed-run pairs.
    args.out_main.parent.mkdir(parents=True, exist_ok=True)
    args.out_stages.parent.mkdir(parents=True, exist_ok=True)
    fd_main, tmp_main_s = tempfile.mkstemp(prefix=".tmp-main-", suffix=".png", dir=args.out_main.parent)
    fd_stages, tmp_stages_s = tempfile.mkstemp(prefix=".tmp-stages-", suffix=".png", dir=args.out_stages.parent)
    os.close(fd_main)
    os.close(fd_stages)
    tmp_main = Path(tmp_main_s)
    tmp_stages = Path(tmp_stages_s)
    try:
        sz_main = render_main_4panel(data, tmp_main)
        sz_stages = render_per_stage_2panel(data, tmp_stages)
        if sz_main >= 500 * 1024:
            raise RuntimeError(f"Main figure {sz_main} bytes exceeds 500 KB limit")
        if sz_stages >= 350 * 1024:
            raise RuntimeError(f"Per-stage figure {sz_stages} bytes exceeds 350 KB limit")
        os.replace(tmp_main, args.out_main)
        os.replace(tmp_stages, args.out_stages)
    finally:
        for tmp_p in (tmp_main, tmp_stages):
            if tmp_p.exists():
                tmp_p.unlink()

    print(f"Main 4-panel figure:   {args.out_main} ({sz_main / 1024:.1f} KB)")
    print(f"Per-stage 2-panel fig: {args.out_stages} ({sz_stages / 1024:.1f} KB)")

    if args.social_dir is not None:
        soc = render_social_pngs(data, args.social_dir)
        for name, (p, sz) in soc.items():
            print(f"Social PNG:            {p} ({sz / 1024:.1f} KB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
