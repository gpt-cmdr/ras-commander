"""Generate the fast-mesh logo family, documentation figures, and social PNGs.

Every mesh figure is rendered directly from real ``ras-commander-fast-mesh``
0.1.0 outputs (published wheel/crate) and real native HEC-RAS 7.0.1 geometry
HDFs for public datasets only:

1. Hero mesh render (``fast-mesh-hero-baldeagle.png``): BaldEagleCrkMulti2D g01
   ``fast-mesh`` 0.1.0 mesh over hillshaded terrain with perimeter, breakline,
   and a breakline-refinement zoom inset.
2. Native vs fast-mesh side-by-side (``fast-mesh-native-vs-fastmesh-muncie.png``):
   Muncie g02 native HEC-RAS 7.0.1 HDF vs ``fast-mesh`` 0.1.0 output with
   byte-for-byte 15/15 table verification and SHA-256 checksums.
3. Scale figure (``fast-mesh-scale-cummins-1p5m.png``): 1,511,766-cell public
   FEMA eBFE Cummins2D mesh (full extent + zoomed cell-level detail).
4. Timing chart (``fast-mesh-timing-benchmark.png``): measured wall-clock
   medians (n = 5) on the four 15/15 identity-checked areas from
   ``docs/benchmarks/2026-11-25-trusted.md`` (1 and 8 threads vs HEC-RAS 7.0.1
   terrain-less geometry preprocessing).
5. Qualification summary (``fast-mesh-qualification-summary.png``): 93
   reference fixtures, 32/34 expanded corpus areas at 15/15 (with the 2
   documented residuals shown explicitly), 142 RAS2025 parity controls, and
   1.5M-cell Windows vs Linux platform notes.

Also emits the ``ras-commander-fast-mesh`` SVG logo and 512/1024 px PNGs
(rendered with headless Microsoft Edge on Windows), plus optional social-ready
PNGs (1200x627 LinkedIn, 1600x900 X, 1080x1080 square) outside the repository.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import h5py
import matplotlib

matplotlib.use("Agg")
import matplotlib.colors as mcolors
import matplotlib.patches as mpatches
import matplotlib.pyplot as plt
from matplotlib.collections import LineCollection
from matplotlib.gridspec import GridSpec
from matplotlib.patches import FancyBboxPatch, Rectangle
import numpy as np
from PIL import Image
import rasterio
from rasterio.windows import from_bounds


# RAS Commander / Okabe-Ito colorblind-safe palette (opaque light-card canvas
# so charts remain sharp and legible in both light and dark documentation themes).
NAVY = "#05386B"
BLUE = "#0B93C7"
VIOLET = "#7B3FBF"
RUST = "#C84B14"
TEAL = "#1E8E62"
AMBER = "#D97706"
SLATE_DARK = "#1E293B"
SLATE_MID = "#475569"
SLATE_LIGHT = "#CBD5E1"
BG_CARD = "#FFFFFF"
BG_SUBTLE = "#F8FAFC"
GRID_COLOR = "#E2E8F0"

# Trusted benchmark medians (n = 5 interleaved runs, warm-up discarded) from
# ras-commander-fast-mesh docs/benchmarks/2026-11-25-trusted.md (15/15 identical).
# Provenance for the 403,801-cell row: public FEMA eBFE / TWDB BLE Texas HUC8 12070205
# (SanGabriel_12070205, LBSG_504 g05); relabeled generically for public figures.
TRUSTED_BENCHMARK = [
    {"label": "BaldEagle g12\n(3,439 cells)", "cells": 3439, "hec": 4.68, "fm1": 0.165, "fm8": 0.150},
    {"label": "BaldEagle g01\n(87,039 cells)", "cells": 87039, "hec": 11.97, "fm1": 0.832, "fm8": 0.477},
    {"label": "Texas eBFE area\n(403,801 cells)", "cells": 403801, "hec": 70.96, "fm1": 5.99, "fm8": 3.13},
    {"label": "Cummins2D\n200 ft eBFE\n(1,511,766 cells)", "cells": 1511766, "hec": 180.76, "fm1": 16.04, "fm8": 8.10},
]

# Official RAS Commander cog path (shared across FAST-HDF, FAST-MAP, FAST-DSS).
RUST_COG_PATH = (
    "M220.01,46.12 L221.44,36.06 L228.56,36.06 L229.99,46.12 A104,104 0 0 1 238.12,46.83 "
    "L241.28,37.17 L248.29,38.40 L247.95,48.56 A104,104 0 0 1 255.84,50.68 L260.63,41.71 "
    "L267.31,44.14 L265.22,54.09 A104,104 0 0 1 272.62,57.54 L278.89,49.54 L285.05,53.10 "
    "L281.26,62.53 A104,104 0 0 1 287.95,67.22 L295.52,60.43 L300.97,65.00 L295.60,73.63 "
    "A104,104 0 0 1 301.37,79.40 L310.00,74.03 L314.57,79.48 L307.78,87.05 A104,104 0 0 1 "
    "312.47,93.74 L321.90,89.95 L325.46,96.11 L317.46,102.38 A104,104 0 0 1 320.91,109.78 "
    "L330.86,107.69 L333.29,114.37 L324.32,119.16 A104,104 0 0 1 326.44,127.05 L336.60,126.71 "
    "L337.83,133.72 L328.17,136.88 A104,104 0 0 1 328.88,145.01 L338.94,146.44 L338.94,153.56 "
    "L328.88,154.99 A104,104 0 0 1 328.17,163.12 L337.83,166.28 L336.60,173.29 L326.44,172.95 "
    "A104,104 0 0 1 324.32,180.84 L333.29,185.63 L330.86,192.31 L320.91,190.22 A104,104 0 0 1 "
    "317.46,197.62 L325.46,203.89 L321.90,210.05 L312.47,206.26 A104,104 0 0 1 307.78,212.95 "
    "L314.57,220.52 L310.00,225.97 L301.37,220.60 A104,104 0 0 1 295.60,226.37 L300.97,235.00 "
    "L295.52,239.57 L287.95,232.78 A104,104 0 0 1 281.26,237.47 L285.05,246.90 L278.89,250.46 "
    "L272.62,242.46 A104,104 0 0 1 265.22,245.91 L267.31,255.86 L260.63,258.29 L255.84,249.32 "
    "A104,104 0 0 1 247.95,251.44 L248.29,261.60 L241.28,262.83 L238.12,253.17 A104,104 0 0 1 "
    "229.99,253.88 L228.56,263.94 L221.44,263.94 L220.01,253.88 A104,104 0 0 1 211.88,253.17 "
    "L208.72,262.83 L201.71,261.60 L202.05,251.44 A104,104 0 0 1 194.16,249.32 L189.37,258.29 "
    "L182.69,255.86 L184.78,245.91 A104,104 0 0 1 177.38,242.46 L171.11,250.46 L164.95,246.90 "
    "L168.74,237.47 A104,104 0 0 1 162.05,232.78 L154.48,239.57 L149.03,235.00 L154.40,226.37 "
    "A104,104 0 0 1 148.63,220.60 L140.00,225.97 L135.43,220.52 L142.22,212.95 A104,104 0 0 1 "
    "137.53,206.26 L128.10,210.05 L124.54,203.89 L132.54,197.62 A104,104 0 0 1 129.09,190.22 "
    "L119.14,192.31 L116.71,185.63 L125.68,180.84 A104,104 0 0 1 123.56,172.95 L113.40,173.29 "
    "L112.17,166.28 L121.83,163.12 A104,104 0 0 1 121.12,154.99 L111.06,153.56 L111.06,146.44 "
    "L121.12,145.01 A104,104 0 0 1 121.83,136.88 L112.17,133.72 L113.40,126.71 L123.56,127.05 "
    "A104,104 0 0 1 125.68,119.16 L116.71,114.37 L119.14,107.69 L129.09,109.78 A104,104 0 0 1 "
    "132.54,102.38 L124.54,96.11 L128.10,89.95 L137.53,93.74 A104,104 0 0 1 142.22,87.05 "
    "L135.43,79.48 L140.00,74.03 L148.63,79.40 A104,104 0 0 1 154.40,73.63 L149.03,65.00 "
    "L154.48,60.43 L162.05,67.22 A104,104 0 0 1 168.74,62.53 L164.95,53.10 L171.11,49.54 "
    "L177.38,57.54 A104,104 0 0 1 184.78,54.09 L182.69,44.14 L189.37,41.71 L194.16,50.68 "
    "A104,104 0 0 1 202.05,48.56 L201.71,38.40 L208.72,37.17 L211.88,46.83 A104,104 0 0 1 "
    "220.01,46.12 Z"
)


def extract_real_mesh_svg_paths(
    fm_hdf: Path,
    ref_hdf: Path,
    area_name: str,
    n_real_cells: int,
    world_center: Tuple[float, float],
    world_half_w: float,
    svg_center: Tuple[float, float],
    svg_half_w: float,
    pad_factor: float = 1.25,
) -> Tuple[str, str, int]:
    """Export real fast-mesh face polylines and enforced breaklines into SVG path strings.

    Preserves exact 1:1 geometric aspect ratio (y inverted to SVG coordinates) and verifies
    15/15 byte equality against the native HEC-RAS 7.0.1 reference HDF before exporting.
    """
    matched, total, _ = compare_hdf_tables(ref_hdf, fm_hdf, area_name)
    if matched != total or total != 15:
        raise ValueError(f"Expected 15/15 match on {area_name} for logo motif, got {matched}/{total}")

    cx, cy = world_center
    sx_c, sy_c = svg_center
    scale = svg_half_w / world_half_w
    pad_w = world_half_w * pad_factor
    x0, x1 = cx - pad_w, cx + pad_w
    y0, y1 = cy - pad_w, cy + pad_w

    with h5py.File(fm_hdf, "r") as f:
        g = f[f"Geometry/2D Flow Areas/{area_name}"]
        fp = g["FacePoints Coordinate"][:]
        f_fp = g["Faces FacePoint Indexes"][:]
        cc = g["Cells Center Coordinate"][:n_real_cells]

    n_cells_visible = int(np.sum(np.hypot(cc[:, 0] - cx, cc[:, 1] - cy) <= world_half_w))

    p0 = fp[f_fp[:, 0]]
    p1 = fp[f_fp[:, 1]]
    mask = (
        (np.maximum(p0[:, 0], p1[:, 0]) >= x0)
        & (np.minimum(p0[:, 0], p1[:, 0]) <= x1)
        & (np.maximum(p0[:, 1], p1[:, 1]) >= y0)
        & (np.minimum(p0[:, 1], p1[:, 1]) <= y1)
    )
    seg0 = p0[mask]
    seg1 = p1[mask]

    def to_svg(pts: np.ndarray) -> np.ndarray:
        sx = sx_c + (pts[:, 0] - cx) * scale
        sy = sy_c - (pts[:, 1] - cy) * scale
        return np.column_stack([sx, sy])

    s0 = to_svg(seg0)
    s1 = to_svg(seg1)
    face_cmds = [f"M{a[0]:.1f},{a[1]:.1f}L{b[0]:.1f},{b[1]:.1f}" for a, b in zip(s0, s1)]

    bls = read_breaklines(ref_hdf)
    bl_cmds: List[str] = []
    for b in bls:
        if b[:, 0].max() < x0 or b[:, 0].min() > x1 or b[:, 1].max() < y0 or b[:, 1].min() > y1:
            continue
        b0 = b[:-1]
        b1 = b[1:]
        seg_in = (
            (np.maximum(b0[:, 0], b1[:, 0]) >= x0)
            & (np.minimum(b0[:, 0], b1[:, 0]) <= x1)
            & (np.maximum(b0[:, 1], b1[:, 1]) >= y0)
            & (np.minimum(b0[:, 1], b1[:, 1]) <= y1)
        )
        idxs = np.where(seg_in)[0]
        if len(idxs) == 0:
            continue
        splits = np.where(np.diff(idxs) > 1)[0] + 1
        for run in np.split(idxs, splits):
            sub = b[run[0] : run[-1] + 2]
            sb = to_svg(sub)
            parts = [f"M{sb[0, 0]:.1f},{sb[0, 1]:.1f}"] + [f"L{pt[0]:.1f},{pt[1]:.1f}" for pt in sb[1:]]
            bl_cmds.append("".join(parts))

    return " ".join(face_cmds), " ".join(bl_cmds), n_cells_visible


def build_logo_svg(faces_d: str, breaklines_d: str, square: bool = False) -> str:
    """Build the ras-commander-fast-mesh SVG using real Muncie T-junction mesh paths."""
    mesh_layer = (
        '      <circle cx="225" cy="150" r="98" fill="url(#mesh-loupe-bg)" />\n'
        f'      <path d="{faces_d}" fill="none" stroke="#05386B" stroke-width="2.00" '
        'stroke-linecap="round" stroke-linejoin="round" stroke-opacity="0.88" />\n'
        f'      <path d="{breaklines_d}" fill="none" stroke="#FFFFFF" stroke-width="7.00" '
        'stroke-linecap="round" stroke-linejoin="round" stroke-opacity="0.72" />\n'
        f'      <path d="{breaklines_d}" fill="none" stroke="#C2410C" stroke-width="4.80" '
        'stroke-linecap="round" stroke-linejoin="round" />'
    )
    emblem_defs = """    <linearGradient id="bg-gradient" x1="0%" y1="0%" x2="100%" y2="100%">
      <stop offset="0%" stop-color="#05386B" />
      <stop offset="100%" stop-color="#0B93C7" />
    </linearGradient>
    <radialGradient id="mesh-loupe-bg" cx="50%" cy="42%" r="60%">
      <stop offset="0%" stop-color="#FFFFFF" />
      <stop offset="100%" stop-color="#E0F2FE" />
    </radialGradient>
    <pattern id="circuit-pattern" patternUnits="userSpaceOnUse" width="50" height="50" patternTransform="rotate(45)">
      <path d="M10,0 L10,50 M0,10 L50,10 M20,20 L30,20 L30,30 M40,10 L40,40 L30,40" fill="none" stroke="#5CDB95" stroke-width="0.5" stroke-opacity="0.3" />
    </pattern>
    <clipPath id="emblem-clip">
      <circle cx="225" cy="150" r="97.5" />
    </clipPath>"""
    if not square:
        return f"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 450 300" width="450" height="300">
  <!-- RAS Commander Native Rust Mesh Engine (fast-mesh): real Muncie g02 breakline T-junction crop from fast-mesh 0.1.0; no HEC/USACE marks -->
  <defs>
{emblem_defs}
  </defs>
  <rect width="450" height="300" fill="url(#bg-gradient)" />
  <rect width="450" height="300" fill="url(#circuit-pattern)" opacity="0.2" />

  <path d="{RUST_COG_PATH}" fill="#B7410E" stroke="#E5652E" stroke-width="2" stroke-linejoin="round" />
  <circle cx="225" cy="150" r="100" fill="#05386B" stroke="#5CDB95" stroke-width="2.5" />
  <g clip-path="url(#emblem-clip)">
{mesh_layer}
  </g>
  <circle cx="225" cy="150" r="99" fill="none" stroke="#5CDB95" stroke-width="2.4" />

  <rect x="55" y="185" width="340" height="50" fill="#05386B" stroke="#5CDB95" stroke-width="2" rx="2" ry="2" />
  <text x="225" y="222" font-family="Arial, sans-serif" font-size="36" font-weight="bold" text-anchor="middle" fill="#EDF5E1">RAS-COMMANDER</text>

  <rect x="60" y="262" width="114" height="24" rx="12" ry="12" fill="#7B3FBF" />
  <text x="117" y="279" font-family="Arial, sans-serif" font-size="14" font-weight="bold" text-anchor="middle" fill="#FFFFFF">FAST-MESH</text>
  <text x="186" y="280" font-family="Arial, sans-serif" font-size="17" font-style="italic" fill="#8EE4AF">Native Rust Mesh Engine</text>
</svg>
"""
    # Square 450x450 emblem for 512x512 and 1024x1024 PNG renders
    return f"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 450 450" width="450" height="450">
  <!-- RAS Commander Native Rust Mesh Engine (fast-mesh) square mark: real Muncie g02 breakline T-junction crop from fast-mesh 0.1.0; no HEC/USACE marks -->
  <defs>
{emblem_defs}
  </defs>
  <rect width="450" height="450" fill="url(#bg-gradient)" />
  <rect width="450" height="450" fill="url(#circuit-pattern)" opacity="0.2" />

  <g transform="translate(0, 52)">
    <path d="{RUST_COG_PATH}" fill="#B7410E" stroke="#E5652E" stroke-width="2" stroke-linejoin="round" />
    <circle cx="225" cy="150" r="100" fill="#05386B" stroke="#5CDB95" stroke-width="2.5" />
    <g clip-path="url(#emblem-clip)">
{mesh_layer}
    </g>
    <circle cx="225" cy="150" r="99" fill="none" stroke="#5CDB95" stroke-width="2.4" />
    <rect x="45" y="185" width="360" height="52" fill="#05386B" stroke="#5CDB95" stroke-width="2" rx="3" ry="3" />
    <text x="225" y="223" font-family="Arial, sans-serif" font-size="37" font-weight="bold" text-anchor="middle" fill="#EDF5E1">RAS-COMMANDER</text>
  </g>

  <rect x="145" y="328" width="160" height="34" rx="17" ry="17" fill="#7B3FBF" />
  <text x="225" y="351" font-family="Arial, sans-serif" font-size="19" font-weight="bold" text-anchor="middle" fill="#FFFFFF">FAST-MESH</text>
  <text x="225" y="394" font-family="Arial, sans-serif" font-size="20" font-style="italic" text-anchor="middle" fill="#8EE4AF">Native Rust Mesh Engine</text>
  <text x="225" y="422" font-family="Consolas, monospace" font-size="13" text-anchor="middle" fill="#CBD5E1">v0.1.0  ·  MIT  ·  Experimental</text>
</svg>
"""


def find_edge() -> Path:
    for candidate in (
        Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Microsoft/Edge/Application/msedge.exe",
        Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Microsoft/Edge/Application/msedge.exe",
    ):
        if candidate.is_file():
            return candidate
    raise FileNotFoundError("Microsoft Edge not found for SVG-to-PNG rendering.")


def render_svg_to_png(svg_text: str, out_png: Path, width: int, height: int) -> None:
    edge = find_edge()
    render_w = max(width, 256) if width < 256 else width
    render_h = max(height, 256) if height < 256 else height
    with tempfile.TemporaryDirectory(prefix="fm-logo-") as tmp:
        tmp_dir = Path(tmp)
        sized = svg_text.replace(
            'viewBox="0 0 450 300" width="450" height="300"',
            f'viewBox="0 0 450 300" width="{render_w}" height="{render_h}"',
            1,
        ).replace(
            'viewBox="0 0 450 450" width="450" height="450"',
            f'viewBox="0 0 450 450" width="{render_w}" height="{render_h}"',
            1,
        )
        html = (
            "<!doctype html><html><head><style>"
            "html,body{margin:0;padding:0;overflow:hidden;background:transparent}svg{display:block}"
            f"</style></head><body>{sized}</body></html>"
        )
        page = tmp_dir / "render.html"
        raw_png = tmp_dir / "raw.png"
        page.write_text(html, encoding="utf-8")
        cmd = [
            str(edge),
            "--headless=new",
            "--disable-gpu",
            "--hide-scrollbars",
            "--force-device-scale-factor=1",
            f"--user-data-dir={tmp_dir / 'profile'}",
            f"--window-size={render_w},{render_h}",
            f"--screenshot={raw_png}",
            page.as_uri(),
        ]
        subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if not raw_png.is_file():
            raise RuntimeError(f"Edge failed to render {out_png}")
        img = Image.open(raw_png).convert("RGBA")
        if img.size != (width, height):
            img = img.resize((width, height), Image.Resampling.LANCZOS)
        img.save(out_png, format="PNG", optimize=True, compress_level=9)
    optimize_png(out_png)


def optimize_png(path: Path, max_kb: int = 480) -> None:
    """Losslessly optimize PNG; quantize cleanly to 256 adaptive colors only if above budget."""
    img = Image.open(path)
    img.save(path, format="PNG", optimize=True, compress_level=9)
    if path.stat().st_size > max_kb * 1024:
        quant = img.convert("RGB").quantize(colors=256, method=Image.Quantize.MEDIANCUT, dither=Image.Dither.NONE)
        quant.save(path, format="PNG", optimize=True, compress_level=9)


def read_mesh_edges(
    hdf_path: Path,
    area_name: str,
    bbox: Optional[Tuple[float, float, float, float]] = None,
) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Read (segments [N, 2, 2], perimeter [M, 2], facepoints [K, 2]) from a 2D area HDF."""
    with h5py.File(hdf_path, "r") as f:
        g = f[f"Geometry/2D Flow Areas/{area_name}"]
        fp = g["FacePoints Coordinate"][:]
        ffp = g["Faces FacePoint Indexes"][:]
        perim = g["Perimeter"][:]
    p0 = fp[ffp[:, 0]]
    p1 = fp[ffp[:, 1]]
    if bbox is not None:
        xmin, xmax, ymin, ymax = bbox
        mask = (
            ((p0[:, 0] >= xmin) & (p0[:, 0] <= xmax) & (p0[:, 1] >= ymin) & (p0[:, 1] <= ymax))
            | ((p1[:, 0] >= xmin) & (p1[:, 0] <= xmax) & (p1[:, 1] >= ymin) & (p1[:, 1] <= ymax))
        )
        p0, p1 = p0[mask], p1[mask]
    segs = np.stack([p0, p1], axis=1)
    return segs, perim, fp


def read_breaklines(hdf_path: Path) -> List[np.ndarray]:
    with h5py.File(hdf_path, "r") as f:
        if "Geometry/2D Flow Area Break Lines" not in f:
            return []
        bl = f["Geometry/2D Flow Area Break Lines"]
        pts = bl["Polyline Points"][:]
        info = bl["Polyline Info"][:]
        lines = []
        for row in info:
            start, count = int(row[0]), int(row[1])
            lines.append(pts[start : start + count])
        return lines


def compute_hillshade(dem: np.ndarray, cellsize: float, azimuth: float = 315.0, altitude: float = 42.0) -> np.ndarray:
    valid = np.isfinite(dem)
    fill = np.nanmedian(dem) if np.any(valid) else 0.0
    arr = np.where(valid, dem, fill).astype(np.float32)
    dy, dx = np.gradient(arr, cellsize, cellsize)
    slope = np.pi / 2.0 - np.arctan(np.hypot(dx, dy))
    aspect = np.arctan2(-dx, dy)
    az = np.deg2rad(azimuth)
    alt = np.deg2rad(altitude)
    hs = np.sin(alt) * np.sin(slope) + np.cos(alt) * np.cos(slope) * np.cos(az - aspect)
    hs = np.clip((hs + 1.0) * 0.5, 0.0, 1.0)
    return np.where(valid, hs, np.nan)


def load_terrain_window(
    tif_path: Path, bbox: Tuple[float, float, float, float], max_dim: int = 1200
) -> Tuple[np.ndarray, np.ndarray, Tuple[float, float, float, float]]:
    xmin, xmax, ymin, ymax = bbox
    with rasterio.open(tif_path) as ds:
        bx0 = max(xmin, ds.bounds.left)
        bx1 = min(xmax, ds.bounds.right)
        by0 = max(ymin, ds.bounds.bottom)
        by1 = min(ymax, ds.bounds.top)
        win = from_bounds(bx0, by0, bx1, by1, ds.transform)
        scale = max(win.width / max_dim, win.height / max_dim, 1.0)
        out_h = max(int(round(win.height / scale)), 16)
        out_w = max(int(round(win.width / scale)), 16)
        dem = ds.read(1, window=win, out_shape=(out_h, out_w), resampling=rasterio.enums.Resampling.bilinear).astype(
            np.float32
        )
        if ds.nodata is not None:
            dem[dem == ds.nodata] = np.nan
        dem[dem < -1e4] = np.nan
        cellsize = abs(ds.transform.a) * scale
        hs = compute_hillshade(dem, cellsize)
        return dem, hs, (bx0, bx1, by0, by1)


def compare_hdf_tables(ref_hdf: Path, cand_hdf: Path, area_name: str) -> Tuple[int, int, Dict[str, str]]:
    """Return (matched, total, sha256_prefix_map) for all non-Perimeter mesh datasets."""
    matched = 0
    total = 0
    digests: Dict[str, str] = {}
    with h5py.File(ref_hdf, "r") as r, h5py.File(cand_hdf, "r") as c:
        rg = r[f"Geometry/2D Flow Areas/{area_name}"]
        cg = c[f"Geometry/2D Flow Areas/{area_name}"]
        for k in sorted(cg.keys()):
            if not isinstance(cg[k], h5py.Dataset) or k == "Perimeter":
                continue
            total += 1
            ra, ca = rg[k][:], cg[k][:]
            rb, cb = ra.tobytes(), ca.tobytes()
            if ra.shape == ca.shape and ra.dtype == ca.dtype and rb == cb:
                matched += 1
            digests[k] = hashlib.sha256(cb).hexdigest()[:12]
    return matched, total, digests


def _style_axis_clean(ax: plt.Axes) -> None:
    ax.set_xticks([])
    ax.set_yticks([])
    for spine in ax.spines.values():
        spine.set_color(SLATE_LIGHT)
        spine.set_linewidth(0.9)


def _add_scalebar(ax: plt.Axes, length_ft: float, label: str, loc: str = "lower left") -> None:
    x0, x1 = ax.get_xlim()
    y0, y1 = ax.get_ylim()
    dx, dy = x1 - x0, y1 - y0
    if loc == "lower left":
        sx = x0 + 0.04 * dx
        sy = y0 + 0.055 * dy
    else:
        sx = x1 - 0.04 * dx - length_ft
        sy = y0 + 0.055 * dy
    ax.plot([sx, sx + length_ft], [sy, sy], color=SLATE_DARK, lw=3.0, solid_capstyle="butt", zorder=20)
    ax.plot([sx, sx + length_ft], [sy, sy], color="#FFFFFF", lw=1.4, solid_capstyle="butt", zorder=21)
    ax.text(
        sx + 0.5 * length_ft,
        sy + 0.022 * dy,
        label,
        ha="center",
        va="bottom",
        fontsize=8.5,
        fontweight="bold",
        color=SLATE_DARK,
        bbox=dict(boxstyle="round,pad=0.22", facecolor="#FFFFFF", edgecolor=SLATE_LIGHT, alpha=0.92),
        zorder=22,
    )


def make_figure_1_hero(
    be_fm_hdf: Path,
    be_ref_hdf: Path,
    be_terrain_tif: Path,
    out_png: Path,
) -> None:
    """Figure 1: BaldEagleCrkMulti2D g01 fast-mesh 0.1.0 over hillshaded DEM + breakline zoom."""
    matched, total, _ = compare_hdf_tables(be_ref_hdf, be_fm_hdf, "BaldEagleCr")
    if matched != total or total != 15:
        raise ValueError(f"Expected 15/15 match on BaldEagle g01, got {matched}/{total}")
    segs_all, perim, fp = read_mesh_edges(be_fm_hdf, "BaldEagleCr")
    breaklines = read_breaklines(be_ref_hdf)
    bl = breaklines[0]

    # Focus main panel on the core valley around the breakline so cells and terrain read crisply
    x0, x1 = float(fp[:, 0].min()), float(fp[:, 0].max())
    y0, y1 = float(fp[:, 1].min()), float(fp[:, 1].max())
    pad_x = 0.04 * (x1 - x0)
    pad_y = 0.06 * (y1 - y0)
    full_bbox = (x0 - pad_x, x1 + pad_x, y0 - pad_y, y1 + pad_y)

    # Zoom box centered on the breakline refinement zone (~3,600 x 2,700 ft)
    bx_mid = float(0.5 * (bl[:, 0].min() + bl[:, 0].max()))
    by_mid = float(0.5 * (bl[:, 1].min() + bl[:, 1].max()))
    zoom_bbox = (bx_mid - 1700.0, bx_mid + 1700.0, by_mid - 1350.0, by_mid + 1350.0)
    segs_zoom, _, _ = read_mesh_edges(be_fm_hdf, "BaldEagleCr", bbox=zoom_bbox)

    dem_full, hs_full, ext_full = load_terrain_window(be_terrain_tif, full_bbox, max_dim=1100)
    dem_zoom, hs_zoom, ext_zoom = load_terrain_window(be_terrain_tif, zoom_bbox, max_dim=900)

    fig = plt.figure(figsize=(12.0, 6.2), dpi=160, facecolor=BG_CARD)
    gs = GridSpec(1, 2, width_ratios=[1.48, 1.0], wspace=0.05, left=0.025, right=0.975, top=0.84, bottom=0.11)
    ax_main = fig.add_subplot(gs[0, 0])
    ax_zoom = fig.add_subplot(gs[0, 1])

    # Shared elevation colormap blended with hillshade
    vmin, vmax = float(np.nanpercentile(dem_full, 2)), float(np.nanpercentile(dem_full, 97))
    terrain_cmap = plt.cm.terrain

    for ax, dem, hs, ext in (
        (ax_main, dem_full, hs_full, ext_full),
        (ax_zoom, dem_zoom, hs_zoom, ext_zoom),
    ):
        norm = np.clip((dem - vmin) / max(vmax - vmin, 1.0), 0.0, 1.0)
        rgb = terrain_cmap(norm)[..., :3]
        shade = np.where(np.isfinite(hs), 0.52 + 0.48 * hs, 1.0)[..., None]
        lit = np.clip(rgb * shade, 0.0, 1.0)
        lit = np.where(np.isfinite(dem)[..., None], lit, 0.96)
        ax.imshow(lit, extent=ext, origin="upper", aspect="equal", zorder=1)

    # Full-extent mesh overlay
    lc_full = LineCollection(segs_all, colors=NAVY, linewidths=0.22, alpha=0.48, zorder=3)
    ax_main.add_collection(lc_full)
    ax_main.plot(perim[:, 0], perim[:, 1], color=NAVY, lw=1.6, zorder=5, label="2D perimeter")
    for b_line in breaklines:
        ax_main.plot(b_line[:, 0], b_line[:, 1], color=RUST, lw=2.0, zorder=6)
    rect = Rectangle(
        (zoom_bbox[0], zoom_bbox[2]),
        zoom_bbox[1] - zoom_bbox[0],
        zoom_bbox[3] - zoom_bbox[2],
        linewidth=2.0,
        edgecolor=VIOLET,
        facecolor=(123 / 255, 63 / 255, 191 / 255, 0.14),
        zorder=8,
    )
    ax_main.add_patch(rect)
    ax_main.set_xlim(full_bbox[0], full_bbox[1])
    ax_main.set_ylim(full_bbox[2], full_bbox[3])
    _style_axis_clean(ax_main)
    _add_scalebar(ax_main, 20000.0, "20,000 ft", loc="lower left")
    ax_main.set_title("Full 2D flow area (87,039 cells · 177,301 faces)", fontsize=10.5, fontweight="bold", color=SLATE_DARK, pad=7)

    # Zoom inset: crisp breakline-aligned cell refinement
    lc_zoom = LineCollection(segs_zoom, colors=NAVY, linewidths=0.72, alpha=0.88, zorder=3)
    ax_zoom.add_collection(lc_zoom)
    for b_line in breaklines:
        ax_zoom.plot(b_line[:, 0], b_line[:, 1], color=RUST, lw=2.6, zorder=6)
        ax_zoom.scatter(b_line[:, 0], b_line[:, 1], s=14, color="#FFFFFF", edgecolor=RUST, linewidth=1.1, zorder=7)
    ax_zoom.set_xlim(zoom_bbox[0], zoom_bbox[1])
    ax_zoom.set_ylim(zoom_bbox[2], zoom_bbox[3])
    ax_zoom.set_aspect("equal", adjustable="box")
    _style_axis_clean(ax_zoom)
    for sp in ax_zoom.spines.values():
        sp.set_color(VIOLET)
        sp.set_linewidth(2.0)
    _add_scalebar(ax_zoom, 500.0, "500 ft", loc="lower right")
    ax_zoom.set_title("Breakline refinement zoom (violet box)", fontsize=10.5, fontweight="bold", color=VIOLET, pad=7)

    # Legend strip
    handles = [
        plt.Line2D([0], [0], color=NAVY, lw=1.6, label="2D perimeter & fast-mesh 0.1.0 faces"),
        plt.Line2D([0], [0], color=RUST, lw=2.4, label="Enforced breakline"),
        mpatches.Patch(facecolor=(123 / 255, 63 / 255, 191 / 255, 0.18), edgecolor=VIOLET, lw=1.8, label="Zoom window"),
    ]
    fig.legend(
        handles=handles,
        loc="lower center",
        bbox_to_anchor=(0.5, 0.032),
        ncol=3,
        frameon=False,
        fontsize=9.2,
    )

    fig.suptitle(
        "ras-commander-fast-mesh 0.1.0 — BaldEagleCrkMulti2D (g01) over Terrain",
        fontsize=14,
        fontweight="bold",
        color=NAVY,
        y=0.955,
    )
    fig.text(
        0.5,
        0.905,
        "Profile: hec701-exact · 87,039 real cells · 15/15 geometry HDF mesh tables byte-identical to HEC-RAS 7.0.1",
        ha="center",
        fontsize=9.8,
        color=SLATE_MID,
    )
    fig.text(
        0.5,
        0.008,
        "Public HEC example project (RasExamples: BaldEagleCrkMulti2D) · Experimental open-source software, independent of HEC/USACE",
        ha="center",
        fontsize=8.0,
        color=SLATE_MID,
    )
    fig.savefig(out_png, dpi=160, facecolor=BG_CARD)
    plt.close(fig)
    optimize_png(out_png)


def make_figure_2_side_by_side(
    muncie_ref_hdf: Path,
    muncie_fm_hdf: Path,
    muncie_terrain_tif: Path,
    out_png: Path,
) -> None:
    """Figure 2: Native HEC-RAS 7.0.1 vs fast-mesh 0.1.0 side-by-side on Muncie g02 with cell-level zoom."""
    area = "2D Interior Area"
    segs_ref, perim_ref, fp_ref = read_mesh_edges(muncie_ref_hdf, area)
    segs_fm, perim_fm, _ = read_mesh_edges(muncie_fm_hdf, area)
    bls = read_breaklines(muncie_ref_hdf)
    matched, total, digests = compare_hdf_tables(muncie_ref_hdf, muncie_fm_hdf, area)
    if matched != total or total != 15:
        raise ValueError(f"Expected 15/15 match on Muncie g02, got {matched}/{total}")

    with h5py.File(muncie_ref_hdf, "r") as f:
        cc_ref = f[f"Geometry/2D Flow Areas/{area}/Cells Center Coordinate"][:5391]
    with h5py.File(muncie_fm_hdf, "r") as f:
        cc_fm = f[f"Geometry/2D Flow Areas/{area}/Cells Center Coordinate"][:5391]

    x0, x1 = float(fp_ref[:, 0].min()), float(fp_ref[:, 0].max())
    y0, y1 = float(fp_ref[:, 1].min()), float(fp_ref[:, 1].max())
    pad_x, pad_y = 0.05 * (x1 - x0), 0.08 * (y1 - y0)
    bbox = (x0 - pad_x, x1 + pad_x, y0 - pad_y, y1 + pad_y)
    dem, hs, ext = load_terrain_window(muncie_terrain_tif, bbox, max_dim=800)

    # Locate the breakline T-junction and build a ~76-cell zoom window (520 x 340 ft)
    d_mat = np.linalg.norm(bls[0][:, None, :] - bls[1][None, :, :], axis=-1)
    i0, i1 = np.unravel_index(int(np.argmin(d_mat)), d_mat.shape)
    jx, jy = 0.5 * (bls[0][i0] + bls[1][i1])
    zoom_bbox = (float(jx - 260.0), float(jx + 260.0), float(jy - 170.0), float(jy + 170.0))
    segs_ref_z, _, _ = read_mesh_edges(muncie_ref_hdf, area, bbox=zoom_bbox)
    segs_fm_z, _, _ = read_mesh_edges(muncie_fm_hdf, area, bbox=zoom_bbox)
    cc_ref_z = cc_ref[
        (cc_ref[:, 0] >= zoom_bbox[0])
        & (cc_ref[:, 0] <= zoom_bbox[1])
        & (cc_ref[:, 1] >= zoom_bbox[2])
        & (cc_ref[:, 1] <= zoom_bbox[3])
    ]
    cc_fm_z = cc_fm[
        (cc_fm[:, 0] >= zoom_bbox[0])
        & (cc_fm[:, 0] <= zoom_bbox[1])
        & (cc_fm[:, 1] >= zoom_bbox[2])
        & (cc_fm[:, 1] <= zoom_bbox[3])
    ]
    n_zoom_cells = len(cc_ref_z)

    fig = plt.figure(figsize=(12.6, 6.7), dpi=145, facecolor=BG_CARD)
    gs = GridSpec(
        2,
        3,
        height_ratios=[1.0, 1.05],
        width_ratios=[1.15, 1.15, 0.88],
        wspace=0.06,
        hspace=0.18,
        left=0.02,
        right=0.98,
        top=0.855,
        bottom=0.075,
    )
    ax_ref = fig.add_subplot(gs[0, 0])
    ax_fm = fig.add_subplot(gs[0, 1])
    ax_ref_z = fig.add_subplot(gs[1, 0])
    ax_fm_z = fig.add_subplot(gs[1, 1])
    ax_card = fig.add_subplot(gs[:, 2])

    vmin, vmax = float(np.nanpercentile(dem, 2)), float(np.nanpercentile(dem, 98))
    norm = np.clip((dem - vmin) / max(vmax - vmin, 1.0), 0.0, 1.0)
    rgb = plt.cm.Greys(0.18 + 0.35 * (1.0 - norm))[..., :3]
    shade = np.where(np.isfinite(hs), 0.72 + 0.28 * hs, 1.0)[..., None]
    bg = np.clip(rgb * shade, 0.0, 1.0)
    bg = np.where(np.isfinite(dem)[..., None], bg, 0.97)

    # Top row: full Muncie 2D area with matching amber zoom box
    for ax, segs, perim, color, title in (
        (ax_ref, segs_ref, perim_ref, BLUE, "Native HEC-RAS 7.0.1 (.g02.hdf) — Full area"),
        (ax_fm, segs_fm, perim_fm, VIOLET, "fast-mesh 0.1.0 (hec701-exact) — Full area"),
    ):
        ax.imshow(bg, extent=ext, origin="upper", aspect="equal", zorder=1)
        ax.add_collection(LineCollection(segs, colors=color, linewidths=0.45, alpha=0.82, zorder=3))
        ax.plot(perim[:, 0], perim[:, 1], color=SLATE_DARK, lw=1.3, zorder=4)
        for bl in bls:
            ax.plot(bl[:, 0], bl[:, 1], color=RUST, lw=1.7, zorder=5)
        ax.add_patch(
            Rectangle(
                (zoom_bbox[0], zoom_bbox[2]),
                zoom_bbox[1] - zoom_bbox[0],
                zoom_bbox[3] - zoom_bbox[2],
                linewidth=2.0,
                edgecolor=AMBER,
                facecolor=(217 / 255, 119 / 255, 6 / 255, 0.22),
                zorder=8,
            )
        )
        ax.set_xlim(bbox[0], bbox[1])
        ax.set_ylim(bbox[2], bbox[3])
        _style_axis_clean(ax)
        _add_scalebar(ax, 2000.0, "2,000 ft", loc="lower left")
        ax.set_title(title, fontsize=10.0, fontweight="bold", color=color, pad=5)

    # Bottom row: ~76-cell breakline junction zoom so individual polygonal faces read crisply at social sizes
    for ax, segs_z, cc_z, color, title in (
        (ax_ref_z, segs_ref_z, cc_ref_z, BLUE, f"Native HEC-RAS 7.0.1 — Breakline zoom ({n_zoom_cells} cells)"),
        (ax_fm_z, segs_fm_z, cc_fm_z, VIOLET, f"fast-mesh 0.1.0 — Breakline zoom ({n_zoom_cells} cells)"),
    ):
        ax.set_facecolor("#FFFFFF")
        ax.add_collection(LineCollection(segs_z, colors=color, linewidths=1.35, alpha=0.95, zorder=3))
        ax.scatter(cc_z[:, 0], cc_z[:, 1], s=11, color=color, alpha=0.55, zorder=4)
        for bl in bls:
            ax.plot(bl[:, 0], bl[:, 1], color=RUST, lw=2.6, zorder=6)
        ax.set_xlim(zoom_bbox[0], zoom_bbox[1])
        ax.set_ylim(zoom_bbox[2], zoom_bbox[3])
        ax.set_aspect("equal", adjustable="box")
        _style_axis_clean(ax)
        for sp in ax.spines.values():
            sp.set_color(AMBER)
            sp.set_linewidth(2.0)
        _add_scalebar(ax, 100.0, "100 ft", loc="lower left")
        ax.set_title(title, fontsize=9.8, fontweight="bold", color=color, pad=5)

    # Third column: full-height byte-for-byte verification card
    ax_card.set_xlim(0, 1)
    ax_card.set_ylim(0, 1)
    ax_card.axis("off")
    card = FancyBboxPatch(
        (0.02, 0.015),
        0.96,
        0.97,
        boxstyle="round,pad=0.015,rounding_size=0.03",
        facecolor=BG_SUBTLE,
        edgecolor=TEAL,
        linewidth=1.8,
    )
    ax_card.add_patch(card)
    ax_card.text(0.5, 0.91, "BYTE-FOR-BYTE CHECK", ha="center", va="center", fontsize=10.5, fontweight="bold", color=TEAL)
    ax_card.text(0.5, 0.80, f"{matched} / {total}", ha="center", va="center", fontsize=30, fontweight="bold", color=NAVY)
    ax_card.text(
        0.5,
        0.70,
        "HDF mesh tables identical\n0 byte differences",
        ha="center",
        va="center",
        fontsize=9.6,
        fontweight="bold",
        color=SLATE_DARK,
    )
    ax_card.plot([0.10, 0.90], [0.61, 0.61], color=SLATE_LIGHT, lw=1.0)
    stats_lines = [
        ("Real cells", "5,391"),
        ("Faces", "11,164"),
        ("FacePoints", "5,774"),
        ("Breaklines", "2"),
        ("Zoom crop", f"{n_zoom_cells} cells"),
    ]
    y = 0.545
    for k, v in stats_lines:
        ax_card.text(0.10, y, k, ha="left", va="center", fontsize=9.1, color=SLATE_MID)
        ax_card.text(0.90, y, v, ha="right", va="center", fontsize=9.1, fontweight="bold", color=SLATE_DARK)
        y -= 0.062
    ax_card.plot([0.10, 0.90], [0.24, 0.24], color=SLATE_LIGHT, lw=1.0)
    ax_card.text(0.10, 0.195, "Matching SHA-256 prefixes:", ha="left", va="center", fontsize=8.2, fontweight="bold", color=SLATE_MID)
    key_tables = [
        ("FacePoints Coord.", digests["FacePoints Coordinate"]),
        ("Cells Center Coord.", digests["Cells Center Coordinate"]),
        ("Faces Cell Indexes", digests["Faces Cell Indexes"]),
    ]
    y = 0.145
    for label, dig in key_tables:
        ax_card.text(0.10, y, f"{label}:", ha="left", va="center", fontsize=7.8, color=SLATE_MID)
        ax_card.text(0.90, y, f"{dig}…", ha="right", va="center", fontsize=7.8, family="monospace", color=TEAL, fontweight="bold")
        y -= 0.044

    fig.suptitle(
        "Native HEC-RAS 7.0.1 vs ras-commander-fast-mesh 0.1.0 — Muncie (g02)",
        fontsize=13.8,
        fontweight="bold",
        color=NAVY,
        y=0.955,
    )
    fig.text(
        0.5,
        0.905,
        "2D Interior Area · Stored seeds · Full extent (top) and 76-cell breakline junction zoom (bottom, amber box) match face for face",
        ha="center",
        fontsize=9.4,
        color=SLATE_MID,
    )
    fig.text(
        0.5,
        0.015,
        "Public HEC example project (RasExamples: Muncie) · Verified directly against HEC-RAS 7.0.1 Muncie.g02.hdf · Independent of HEC/USACE",
        ha="center",
        fontsize=8.0,
        color=SLATE_MID,
    )
    fig.savefig(out_png, dpi=145, facecolor=BG_CARD)
    plt.close(fig)
    optimize_png(out_png)


def _poly_quality_metrics(pts: np.ndarray) -> Tuple[float, float, int]:
    """Return (min_interior_angle_deg, isoperimetric_q, n_faces) for a 2D cell polygon."""
    n = len(pts)
    if n < 3:
        return 0.0, 0.0, n
    x, y = pts[:, 0], pts[:, 1]
    area = 0.5 * abs(float(np.dot(x, np.roll(y, -1)) - np.dot(y, np.roll(x, -1))))
    diffs = np.roll(pts, -1, axis=0) - pts
    lens = np.hypot(diffs[:, 0], diffs[:, 1])
    perim = float(lens.sum())
    if perim <= 1e-9 or area <= 1e-9:
        return 0.0, 0.0, n
    iso = 4.0 * math.pi * area / (perim * perim)
    v_prev = np.roll(pts, 1, axis=0) - pts
    v_next = np.roll(pts, -1, axis=0) - pts
    n_prev = np.hypot(v_prev[:, 0], v_prev[:, 1])
    n_next = np.hypot(v_next[:, 0], v_next[:, 1])
    cos_a = np.sum(v_prev * v_next, axis=1) / np.maximum(n_prev * n_next, 1e-12)
    angles_deg = np.degrees(np.arccos(np.clip(cos_a, -1.0, 1.0)))
    return float(angles_deg.min()), float(iso), n


def select_cummins_zoom_candidates(
    fp: np.ndarray,
    f_fp: np.ndarray,
    cc_real: np.ndarray,
    c_fp_idx: np.ndarray,
    bls: List[np.ndarray],
    preview_dir: Optional[Path] = None,
) -> List[Dict[str, object]]:
    """Score Cummins2D breakline windows objectively and return top spatially distinct candidates."""
    candidates = []
    for bi, b in enumerate(bls):
        if len(b) < 4:
            continue
        seglens = np.hypot(np.diff(b[:, 0]), np.diff(b[:, 1]))
        total_len = float(seglens.sum())
        if total_len < 2800.0:
            continue
        cum = np.concatenate([[0.0], np.cumsum(seglens)])
        for s in np.arange(1500.0, total_len - 1500.0, 3500.0):
            idx = min(max(int(np.searchsorted(cum, s)), 1), len(b) - 2)
            p = b[idx]
            candidates.append((float(p[0]), float(p[1]), bi))

    bl_bboxes = np.array([[b[:, 0].min(), b[:, 0].max(), b[:, 1].min(), b[:, 1].max()] for b in bls])
    half_w, half_h = 1800.0, 1450.0  # 3,600 x 2,900 ft window (~250 cells)

    bsize = 2000.0
    x0_all, y0_all = float(cc_real[:, 0].min()), float(cc_real[:, 1].min())
    gx = ((cc_real[:, 0] - x0_all) / bsize).astype(np.int32)
    gy = ((cc_real[:, 1] - y0_all) / bsize).astype(np.int32)
    keys = gx.astype(np.int64) * 100000 + gy.astype(np.int64)
    order = np.argsort(keys)
    keys_s = keys[order]
    uniq_k, starts, counts = np.unique(keys_s, return_index=True, return_counts=True)
    bucket_map = dict(zip(uniq_k.tolist(), zip(starts.tolist(), counts.tolist())))

    scored: List[Dict[str, object]] = []
    for cx, cy, bi in candidates:
        x0, x1 = cx - half_w, cx + half_w
        y0, y1 = cy - half_h, cy + half_h
        ix0, ix1 = int((x0 - x0_all) / bsize), int((x1 - x0_all) / bsize)
        iy0, iy1 = int((y0 - y0_all) / bsize), int((y1 - y0_all) / bsize)
        cell_ids = []
        for ix in range(ix0, ix1 + 1):
            for iy in range(iy0, iy1 + 1):
                hit = bucket_map.get(ix * 100000 + iy)
                if hit is not None:
                    st, cnt = hit
                    cell_ids.append(order[st : st + cnt])
        if not cell_ids:
            continue
        cids = np.concatenate(cell_ids)
        cxy = cc_real[cids]
        cids = cids[(cxy[:, 0] >= x0) & (cxy[:, 0] <= x1) & (cxy[:, 1] >= y0) & (cxy[:, 1] <= y1)]
        if len(cids) < 180 or len(cids) > 420:
            continue

        bl_hits = np.where(
            (bl_bboxes[:, 1] >= x0) & (bl_bboxes[:, 0] <= x1) & (bl_bboxes[:, 3] >= y0) & (bl_bboxes[:, 2] <= y1)
        )[0]
        bl_len_in = 0.0
        for hbi in bl_hits:
            b = bls[hbi]
            m = (b[:, 0] >= x0) & (b[:, 0] <= x1) & (b[:, 1] >= y0) & (b[:, 1] <= y1)
            if m.sum() >= 2:
                pts_in = b[m]
                bl_len_in += float(np.hypot(np.diff(pts_in[:, 0]), np.diff(pts_in[:, 1])).sum())
        if bl_len_in < 2400.0:
            continue

        min_angles = []
        isos = []
        n_faces_list = []
        non_quad = 0
        for cid in cids:
            row = c_fp_idx[cid]
            vids = row[row >= 0]
            if len(vids) < 3:
                continue
            ang, iso, nv = _poly_quality_metrics(fp[vids])
            min_angles.append(ang)
            isos.append(iso)
            n_faces_list.append(nv)
            if nv != 4:
                non_quad += 1
        if len(min_angles) < 150 or non_quad < 12:
            continue

        ang_a = np.array(min_angles)
        iso_a = np.array(isos)
        nf_a = np.array(n_faces_list)
        worst_ang = float(ang_a.min())
        p05_ang = float(np.percentile(ang_a, 5))
        worst_iso = float(iso_a.min())
        p05_iso = float(np.percentile(iso_a, 5))
        sliver_frac = float(np.mean((ang_a < 45.0) | (iso_a < 0.55)))
        max_faces = int(nf_a.max())
        mean_faces = float(nf_a.mean())
        high_face_frac = float(np.mean(nf_a >= 7))

        # Objective composite mesh-quality score (rewards high interior angle, high isoperimetric
        # quotient, zero slivers, bounded faces/cell, and full-width breakline coverage).
        score = (
            1.4 * worst_ang
            + 0.8 * p05_ang
            + 75.0 * worst_iso
            + 40.0 * p05_iso
            - 240.0 * sliver_frac
            - 25.0 * max(0, max_faces - 6)
            - 100.0 * high_face_frac
            + 12.0 * min(bl_len_in, 4500.0) / 4500.0
        )
        scored.append(
            {
                "score": score,
                "cx": cx,
                "cy": cy,
                "bbox": (x0, x1, y0, y1),
                "n_cells": len(cids),
                "bl_len_in": bl_len_in,
                "worst_angle": worst_ang,
                "p05_angle": p05_ang,
                "worst_iso": worst_iso,
                "p05_iso": p05_iso,
                "sliver_pct": 100.0 * sliver_frac,
                "max_faces": max_faces,
                "mean_faces": mean_faces,
                "bi": bi,
            }
        )

    scored.sort(key=lambda d: float(d["score"]), reverse=True)
    top: List[Dict[str, object]] = []
    for cand in scored:
        if all(math.hypot(float(cand["cx"]) - float(t["cx"]), float(cand["cy"]) - float(t["cy"])) >= 8000.0 for t in top):
            top.append(cand)
            if len(top) >= 3:
                break

    if preview_dir is not None and top:
        preview_dir.mkdir(parents=True, exist_ok=True)
        p0_all = fp[f_fp[:, 0]]
        p1_all = fp[f_fp[:, 1]]
        for rank, t in enumerate(top, 1):
            x0, x1, y0, y1 = t["bbox"]  # type: ignore[misc]
            mask = (
                (np.maximum(p0_all[:, 0], p1_all[:, 0]) >= x0)
                & (np.minimum(p0_all[:, 0], p1_all[:, 0]) <= x1)
                & (np.maximum(p0_all[:, 1], p1_all[:, 1]) >= y0)
                & (np.minimum(p0_all[:, 1], p1_all[:, 1]) <= y1)
            )
            segs = np.stack([p0_all[mask], p1_all[mask]], axis=1)
            zoom_bls = [
                b
                for b in bls
                if (b[:, 0].max() >= x0 and b[:, 0].min() <= x1 and b[:, 1].max() >= y0 and b[:, 1].min() <= y1)
            ]
            fig, ax = plt.subplots(figsize=(7.4, 6.1), dpi=150, facecolor="#FFFFFF")
            ax.set_facecolor("#FFFFFF")
            ax.add_collection(LineCollection(segs, colors=NAVY, linewidths=0.78, alpha=0.88, zorder=3))
            if zoom_bls:
                ax.add_collection(LineCollection(zoom_bls, colors=RUST, linewidths=2.4, alpha=0.95, zorder=6))
            ax.set_xlim(x0, x1)
            ax.set_ylim(y0, y1)
            ax.set_aspect("equal", adjustable="box")
            _style_axis_clean(ax)
            for sp in ax.spines.values():
                sp.set_color(VIOLET)
                sp.set_linewidth(2.0)
            _add_scalebar(ax, 1000.0, "1,000 ft", loc="lower right")
            ax.set_title(
                f"Cummins2D Zoom Candidate #{rank} — Objective Score {t['score']:.1f}\n"
                f"min angle {t['worst_angle']:.1f}° (p05 {t['p05_angle']:.1f}°) · min iso {t['worst_iso']:.2f} · "
                f"slivers {t['sliver_pct']:.1f}% · faces {t['mean_faces']:.2f} (max {t['max_faces']}) · {t['n_cells']} cells",
                fontsize=8.4,
                fontweight="bold",
                color=NAVY,
                pad=8,
            )
            out_prev = preview_dir / f"cummins-zoom-preview-{rank}.png"
            fig.tight_layout()
            fig.savefig(out_prev, dpi=150, facecolor="#FFFFFF")
            plt.close(fig)
            optimize_png(out_prev)

    return top


def make_figure_3_cummins_scale(
    cummins_fm_hdf: Path,
    cummins_ref_hdf: Path,
    out_png: Path,
    preview_dir: Optional[Path] = None,
    candidate_rank: int = 3,
) -> List[Dict[str, object]]:
    """Figure 3: 1.5M-cell public FEMA eBFE Cummins2D mesh (full extent + objectively scored breakline zoom)."""
    area = "Cummins2D"
    matched, total, _ = compare_hdf_tables(cummins_ref_hdf, cummins_fm_hdf, area)
    if matched != total or total != 15:
        raise ValueError(f"Expected 15/15 match on Cummins2D g01, got {matched}/{total}")
    with h5py.File(cummins_fm_hdf, "r") as f:
        g = f[f"Geometry/2D Flow Areas/{area}"]
        fp = g["FacePoints Coordinate"][:]
        f_fp = g["Faces FacePoint Indexes"][:]
        cc = g["Cells Center Coordinate"][:]
        c_fp_idx = g["Cells FacePoint Indexes"][:1511766]
        perim = g["Perimeter"][:]
        n_faces = int(g["Faces Cell Indexes"].shape[0])
    n_real = 1511766
    cc_real = cc[:n_real]
    bls = read_breaklines(cummins_ref_hdf)

    x0, x1 = float(fp[:, 0].min()), float(fp[:, 0].max())
    y0, y1 = float(fp[:, 1].min()), float(fp[:, 1].max())
    pad_x, pad_y = 0.04 * (x1 - x0), 0.06 * (y1 - y0)
    full_bbox = (x0 - pad_x, x1 + pad_x, y0 - pad_y, y1 + pad_y)

    # Compute local cell-center density on a grid aligned to 1,000 ft (exact 5x multiple of 200 ft base cell)
    # so regular 200 ft cells have uniform density with zero moire aliasing and breakline refinement pops cleanly
    x_grid = np.arange(full_bbox[0], full_bbox[1] + 1000.0, 1000.0)
    y_grid = np.arange(full_bbox[2], full_bbox[3] + 1000.0, 1000.0)
    H, xedges, yedges = np.histogram2d(cc_real[:, 0], cc_real[:, 1], bins=[x_grid, y_grid])

    # Objectively select the cleanest breakline-aligned band in Cummins2D
    top_candidates = select_cummins_zoom_candidates(fp, f_fp, cc_real, c_fp_idx, bls, preview_dir=preview_dir)
    chosen = top_candidates[min(max(candidate_rank - 1, 0), len(top_candidates) - 1)]
    zoom_bbox = chosen["bbox"]  # type: ignore[assignment]
    segs_zoom, _, _ = read_mesh_edges(cummins_fm_hdf, area, bbox=zoom_bbox)

    fig = plt.figure(figsize=(12.2, 6.2), dpi=160, facecolor=BG_CARD)
    gs = GridSpec(1, 2, width_ratios=[1.35, 1.0], wspace=0.06, left=0.025, right=0.975, top=0.83, bottom=0.11)
    ax_full = fig.add_subplot(gs[0, 0])
    ax_zoom = fig.add_subplot(gs[0, 1])

    # Render full 1.5M-cell mesh density raster (contrast-stretched real cell count per 1,000 ft bin)
    H_disp = np.where(H.T > 0, H.T, np.nan)
    cmap = mcolors.LinearSegmentedColormap.from_list("mesh_density", ["#BAE6FD", "#38BDF8", "#0284C7", "#1E3A8A"])
    ax_full.set_facecolor(BG_SUBTLE)
    ax_full.imshow(
        H_disp,
        extent=[xedges[0], xedges[-1], yedges[0], yedges[-1]],
        origin="lower",
        cmap=cmap,
        vmin=20.0,
        vmax=65.0,
        aspect="equal",
        interpolation="bilinear",
        zorder=2,
    )
    # Overlay breaklines and perimeter
    bl_lc = LineCollection(bls, colors=RUST, linewidths=0.48, alpha=0.72, zorder=4)
    ax_full.add_collection(bl_lc)
    ax_full.plot(perim[:, 0], perim[:, 1], color=NAVY, lw=1.2, zorder=5)
    # Highlight the chosen zoom window clearly on the watershed extent
    rect_halo = Rectangle(
        (zoom_bbox[0] - 800.0, zoom_bbox[2] - 800.0),
        (zoom_bbox[1] - zoom_bbox[0]) + 1600.0,
        (zoom_bbox[3] - zoom_bbox[2]) + 1600.0,
        linewidth=2.4,
        edgecolor="#FFFFFF",
        facecolor="none",
        zorder=7,
    )
    ax_full.add_patch(rect_halo)
    rect = Rectangle(
        (zoom_bbox[0], zoom_bbox[2]),
        zoom_bbox[1] - zoom_bbox[0],
        zoom_bbox[3] - zoom_bbox[2],
        linewidth=2.2,
        edgecolor=VIOLET,
        facecolor=(123 / 255, 63 / 255, 191 / 255, 0.25),
        zorder=8,
    )
    ax_full.add_patch(rect)
    ax_full.set_xlim(full_bbox[0], full_bbox[1])
    ax_full.set_ylim(full_bbox[2], full_bbox[3])
    _style_axis_clean(ax_full)
    _add_scalebar(ax_full, 100000.0, "100,000 ft (~18.9 mi)", loc="lower left")
    ax_full.set_title(
        f"Full watershed extent ({n_real:,} cells · {len(bls)} breaklines)",
        fontsize=10.5,
        fontweight="bold",
        color=SLATE_DARK,
        pad=7,
    )
    ax_full.text(
        0.97,
        0.95,
        f"{n_real:,} real cells\n{n_faces:,} faces\n{len(fp):,} facepoints\n8.1 s @ 8 threads",
        transform=ax_full.transAxes,
        ha="right",
        va="top",
        fontsize=8.6,
        fontweight="bold",
        color=NAVY,
        bbox=dict(boxstyle="round,pad=0.38", facecolor="#FFFFFF", edgecolor=NAVY, alpha=0.94, lw=1.1),
        zorder=15,
    )

    # Zoomed panel: clean breakline-aligned band transitioning smoothly into the 200 ft base grid
    ax_zoom.set_facecolor("#FFFFFF")
    ax_zoom.add_collection(LineCollection(segs_zoom, colors=NAVY, linewidths=0.72, alpha=0.88, zorder=3))
    zoom_bls = [
        b
        for b in bls
        if (b[:, 0].max() >= zoom_bbox[0] and b[:, 0].min() <= zoom_bbox[1] and b[:, 1].max() >= zoom_bbox[2] and b[:, 1].min() <= zoom_bbox[3])
    ]
    if zoom_bls:
        ax_zoom.add_collection(LineCollection(zoom_bls, colors=RUST, linewidths=2.4, alpha=0.95, zorder=6))
    ax_zoom.set_xlim(zoom_bbox[0], zoom_bbox[1])
    ax_zoom.set_ylim(zoom_bbox[2], zoom_bbox[3])
    ax_zoom.set_aspect("equal", adjustable="box")
    _style_axis_clean(ax_zoom)
    for sp in ax_zoom.spines.values():
        sp.set_color(VIOLET)
        sp.set_linewidth(2.0)
    _add_scalebar(ax_zoom, 1000.0, "1,000 ft", loc="lower right")
    ax_zoom.set_title(
        f"Breakline-aligned zoom ({chosen['n_cells']} cells · 3,600 × 2,900 ft window)",
        fontsize=10.3,
        fontweight="bold",
        color=VIOLET,
        pad=7,
    )

    handles = [
        mpatches.Patch(facecolor="#38BDF8", edgecolor=NAVY, label="Cell density (darker = finer breakline refinement)"),
        plt.Line2D([0], [0], color=RUST, lw=2.0, label="Enforced breaklines (899)"),
        mpatches.Patch(facecolor=(123 / 255, 63 / 255, 191 / 255, 0.22), edgecolor=VIOLET, lw=1.8, label="Zoom window"),
    ]
    fig.legend(handles=handles, loc="lower center", bbox_to_anchor=(0.5, 0.032), ncol=3, frameon=False, fontsize=9.0)

    fig.suptitle(
        "Scale Test: 1,511,766-Cell Public FEMA eBFE Mesh (Cummins2D) — fast-mesh 0.1.0",
        fontsize=13.5,
        fontweight="bold",
        color=NAVY,
        y=0.95,
    )
    fig.text(
        0.5,
        0.895,
        "15/15 geometry HDF tables byte-identical to HEC-RAS 7.0.1 (stored seeds, Windows & Linux; generated + --repair 15/15 on Windows)",
        ha="center",
        fontsize=9.3,
        color=SLATE_MID,
    )
    fig.text(
        0.5,
        0.008,
        "Public FEMA eBFE model (TX HUC8 12090301, Cummins2D 200 ft) · Rendered from ras-commander-fast-mesh 0.1.0 output · Independent of HEC/USACE",
        ha="center",
        fontsize=7.9,
        color=SLATE_MID,
    )
    fig.savefig(out_png, dpi=160, facecolor=BG_CARD)
    plt.close(fig)
    optimize_png(out_png)
    return top_candidates


def make_figure_4_timing(out_png: Path) -> None:
    """Figure 4: Measured wall-clock timing on the 4 identity-checked 15/15 areas."""
    labels = [r["label"] for r in TRUSTED_BENCHMARK]
    hec = np.array([r["hec"] for r in TRUSTED_BENCHMARK])
    fm1 = np.array([r["fm1"] for r in TRUSTED_BENCHMARK])
    fm8 = np.array([r["fm8"] for r in TRUSTED_BENCHMARK])
    x = np.arange(len(labels))
    w = 0.25

    fig, (ax_time, ax_ratio) = plt.subplots(
        1, 2, figsize=(12.6, 5.6), dpi=160, facecolor=BG_CARD, gridspec_kw={"width_ratios": [1.30, 1.0], "wspace": 0.42}
    )
    fig.subplots_adjust(left=0.075, right=0.975, top=0.80, bottom=0.20)

    # Left panel: wall-clock seconds (log scale so 0.15 s and 180.8 s are both readable)
    ax_time.set_facecolor(BG_SUBTLE)
    b_hec = ax_time.bar(x - w, hec, width=w, color="#64748B", edgecolor=SLATE_DARK, lw=0.7, label="HEC-RAS 7.0.1 (terrain-less)", zorder=3)
    b_fm1 = ax_time.bar(x, fm1, width=w, color=BLUE, edgecolor=NAVY, lw=0.7, label="fast-mesh (1 thread)", zorder=3)
    b_fm8 = ax_time.bar(x + w, fm8, width=w, color=VIOLET, edgecolor="#4C1D95", lw=0.7, label="fast-mesh (8 threads)", zorder=3)
    ax_time.set_yscale("log")
    ax_time.set_ylim(0.08, 450)
    ax_time.set_xticks(x)
    ax_time.set_xticklabels(labels, fontsize=8.6, color=SLATE_DARK)
    ax_time.set_ylabel("Median wall time (seconds, log scale)", fontsize=9.8, fontweight="bold", color=SLATE_DARK)
    ax_time.set_title("Wall-clock time (15/15 identical mesh tables)", fontsize=10.8, fontweight="bold", color=NAVY, pad=8)
    ax_time.grid(axis="y", color=GRID_COLOR, lw=0.8, zorder=0)
    ax_time.spines["top"].set_visible(False)
    ax_time.spines["right"].set_visible(False)
    ax_time.legend(loc="upper left", frameon=True, facecolor="#FFFFFF", edgecolor=SLATE_LIGHT, fontsize=8.4)

    for bars, fmt in ((b_hec, "{:.1f}s"), (b_fm1, "{:.2f}s"), (b_fm8, "{:.2f}s")):
        for bar in bars:
            h = bar.get_height()
            txt = f"{h:.2f}s" if h < 1.0 else f"{h:.1f}s"
            ax_time.text(
                bar.get_x() + bar.get_width() / 2.0,
                h * 1.15,
                txt,
                ha="center",
                va="bottom",
                fontsize=7.4,
                fontweight="bold",
                color=SLATE_DARK,
                rotation=0,
            )

    # Right panel: speedup ratio (HEC-RAS / fast-mesh)
    ax_ratio.set_facecolor(BG_SUBTLE)
    y_pos = np.arange(len(labels))
    r8 = hec / fm8
    r1 = hec / fm1
    bh = 0.34
    ax_ratio.barh(y_pos + bh / 2, r8, height=bh, color=VIOLET, edgecolor="#4C1D95", lw=0.7, label="8 threads", zorder=3)
    ax_ratio.barh(y_pos - bh / 2, r1, height=bh, color=BLUE, edgecolor=NAVY, lw=0.7, label="1 thread", zorder=3)
    short_y = [
        "BaldEagle g12\n(3,439 cells)",
        "BaldEagle g01\n(87,039 cells)",
        "Texas eBFE area\n(403,801 cells)",
        "Cummins2D\n(1,511,766 cells)",
    ]
    ax_ratio.set_yticks(y_pos)
    ax_ratio.set_yticklabels(short_y, fontsize=8.4, color=SLATE_DARK)
    ax_ratio.invert_yaxis()
    ax_ratio.set_xlim(0, 38)
    ax_ratio.set_xlabel("Speedup ratio vs. terrain-less HEC-RAS 7.0.1 (×)", fontsize=9.4, fontweight="bold", color=SLATE_DARK)
    ax_ratio.set_title("Measured speedup (ratio of medians)", fontsize=10.8, fontweight="bold", color=NAVY, pad=8)
    ax_ratio.grid(axis="x", color=GRID_COLOR, lw=0.8, zorder=0)
    ax_ratio.spines["top"].set_visible(False)
    ax_ratio.spines["right"].set_visible(False)
    ax_ratio.legend(loc="lower right", frameon=True, facecolor="#FFFFFF", edgecolor=SLATE_LIGHT, fontsize=8.4)
    for i, (v8, v1) in enumerate(zip(r8, r1)):
        ax_ratio.text(v8 + 0.6, i + bh / 2, f"{v8:.1f}×", va="center", ha="left", fontsize=8.4, fontweight="bold", color=VIOLET)
        ax_ratio.text(v1 + 0.6, i - bh / 2, f"{v1:.1f}×", va="center", ha="left", fontsize=8.4, fontweight="bold", color=NAVY)

    fig.suptitle(
        "Controlled Timing: fast-mesh vs. HEC-RAS 7.0.1 Geometry Preprocessing",
        fontsize=13.8,
        fontweight="bold",
        color=NAVY,
        y=0.95,
    )
    fig.text(
        0.5,
        0.892,
        "Stored seeds · Same host, single session, interleaved runs (n = 5, warm-up discarded) · All 4 areas verified 15/15 tables identical",
        ha="center",
        fontsize=9.3,
        color=SLATE_MID,
    )
    fig.text(
        0.5,
        0.025,
        "Note: HEC-RAS 7.0.1 runs are terrain-less geometry compiles launched via RAS Commander (native_worker_threads=1). HEC-RAS also performs geometry work\n"
        "(process startup, connections, boundary lines, and property-table checks) that fast-mesh does not. Source: docs/benchmarks/2026-11-25-trusted.md.",
        ha="center",
        fontsize=7.9,
        color=SLATE_MID,
    )
    fig.savefig(out_png, dpi=160, facecolor=BG_CARD)
    plt.close(fig)
    optimize_png(out_png)


def make_figure_5_qualification(out_png: Path) -> None:
    """Figure 5: Qualification summary graphic showing passes AND honest residuals."""
    fig = plt.figure(figsize=(12.4, 6.6), dpi=160, facecolor=BG_CARD)

    # Top panel: horizontal stacked qualification bars with generous left margin for full labels
    ax_bar = fig.add_axes([0.24, 0.48, 0.72, 0.34])
    ax_bar.set_facecolor(BG_SUBTLE)
    categories = [
        "Reference fixtures\n(legacy-compare, stored + gen.)",
        "Expanded corpus\n(stored seeds, 15/15 byte-exact)",
        "Expanded corpus\n(ras2025-exact, ≤600k cap)",
        "RAS2025 face-centric\nparity controls (1,704 fields)",
        "RAS2025 native projects\n(bit-exact facepoints)",
    ]
    passed = np.array([93, 32, 32, 142, 129])
    totals = np.array([93, 34, 32, 142, 134])
    pct_pass = 100.0 * passed / totals
    pct_res = 100.0 - pct_pass
    y = np.arange(len(categories))

    ax_bar.barh(y, pct_pass, height=0.58, color=TEAL, edgecolor="#0F5132", lw=0.6, label="Matched / passed", zorder=3)
    ax_bar.barh(y, pct_res, left=pct_pass, height=0.58, color=AMBER, edgecolor="#92400E", lw=0.6, label="Documented residuals / exceptions", zorder=3)
    ax_bar.set_yticks(y)
    ax_bar.set_yticklabels(categories, fontsize=8.8, fontweight="bold", color=SLATE_DARK)
    ax_bar.invert_yaxis()
    ax_bar.set_xlim(0, 122)
    ax_bar.set_xticks([0, 25, 50, 75, 100])
    ax_bar.set_xticklabels(["0%", "25%", "50%", "75%", "100%"], fontsize=8.5, color=SLATE_MID)
    ax_bar.grid(axis="x", color=GRID_COLOR, lw=0.8, zorder=0)
    ax_bar.spines["top"].set_visible(False)
    ax_bar.spines["right"].set_visible(False)
    ax_bar.legend(
        loc="lower right",
        bbox_to_anchor=(1.0, 1.02),
        ncol=2,
        frameon=False,
        fontsize=8.6,
    )
    for i, (p, t, pct) in enumerate(zip(passed, totals, pct_pass)):
        note = f"{p} / {t} ({pct:.1f}%)" if p < t else f"{p} / {t} (100%)"
        ax_bar.text(101.5, i, note, va="center", ha="left", fontsize=8.8, fontweight="bold", color=NAVY if p == t else "#92400E")

    # Bottom-left card: Honest residuals & known limits (full half-width, zero text collision)
    ax_lim = fig.add_axes([0.04, 0.075, 0.455, 0.345])
    ax_lim.set_xlim(0, 1)
    ax_lim.set_ylim(0, 1)
    ax_lim.axis("off")
    ax_lim.add_patch(
        FancyBboxPatch((0.015, 0.03), 0.97, 0.94, boxstyle="round,pad=0.01,rounding_size=0.03", facecolor="#FFFBEB", edgecolor=AMBER, lw=1.5)
    )
    ax_lim.text(0.035, 0.92, "Documented residuals & stated limits (0.1.0)", fontsize=10.2, fontweight="bold", color="#92400E", va="top")
    # Provenance for the 13/15 residual: public FEMA eBFE / TWDB BLE Texas HUC8 12070205
    # (SanGabriel_12070205, LBSG_503); relabeled generically for public figures.
    limit_bullets = [
        "• Expanded corpus (2 of 34 areas below 15/15 stored-seed): one Texas eBFE area\n  at 13/15 and one 1.05M-cell corpus area at 11/15 (known gap L701-21).",
        "• RAS2025 native projects: 5 of 134 projects have pinned documented exceptions.",
        "• Curved RAS2025 channels (FC-05): short, strongly curved channel regions can\n  fail to mesh on both quad paths (3 of 120 stress cases).",
        "• Non-Windows publishing (EXP-05): POSIX directory rename is not race-free\n  against an empty directory created after the preflight check.",
        "• Out of scope for 0.1.0: hec701-fast, ras2025-fast, rascmdr-7x; no macOS wheels.",
    ]
    yy = 0.79
    for b in limit_bullets:
        ax_lim.text(0.035, yy, b, fontsize=8.0, color=SLATE_DARK, va="top", linespacing=1.28)
        n_lines = b.count("\n") + 1
        yy -= 0.072 * n_lines + 0.032

    # Bottom-right card: 1.5M-cell Cummins & Windows vs. Linux
    ax_plat = fig.add_axes([0.515, 0.075, 0.445, 0.345])
    ax_plat.set_xlim(0, 1)
    ax_plat.set_ylim(0, 1)
    ax_plat.axis("off")
    ax_plat.add_patch(
        FancyBboxPatch((0.015, 0.03), 0.97, 0.94, boxstyle="round,pad=0.01,rounding_size=0.03", facecolor=BG_SUBTLE, edgecolor=NAVY, lw=1.4)
    )
    ax_plat.text(0.035, 0.92, "1.5M-cell Cummins2D & Windows vs. Linux", fontsize=10.2, fontweight="bold", color=NAVY, va="top")
    plat_bullets = [
        "• Stored seeds (Windows & Linux): 15 / 15 HDF tables byte-identical to\n  HEC-RAS 7.0.1 (1,511,766 cells, 3,103,758 faces).",
        "• Generated seeds + --repair (Windows, bundled netpow32.exe): 15 / 15\n  tables byte-identical; 1,511,766 / 1,511,766 seeds match exactly.",
        "• Generated seeds + --repair (Linux, no x86 netpow32.exe): 6 / 15 tables\n  match the Windows archive (seed delta ≤ 1.12e-8); Linux runs withhold\n  the official_equivalent label whenever x86 helper calls are needed.",
        "• Default in RAS Commander: native HEC-RAS stays default; validate your\n  own project with RasEngineQualification.validate_mesh() first.",
    ]
    yy = 0.79
    for b in plat_bullets:
        ax_plat.text(0.035, yy, b, fontsize=8.0, color=SLATE_DARK, va="top", linespacing=1.28)
        n_lines = b.count("\n") + 1
        yy -= 0.072 * n_lines + 0.036

    fig.suptitle(
        "ras-commander-fast-mesh 0.1.0 — Qualification Summary & Honest Limits",
        fontsize=13.8,
        fontweight="bold",
        color=NAVY,
        y=0.955,
    )
    fig.text(
        0.5,
        0.902,
        "Verified on published v0.1.0 (a46d6774) across reference fixtures, 34-area corpus, 1.5M-cell eBFE, and RAS2025 controls",
        ha="center",
        fontsize=9.3,
        color=SLATE_MID,
    )
    fig.text(
        0.5,
        0.022,
        "Experimental, research-stage software — not for regulatory or design use without independent review · Independent of HEC/USACE",
        ha="center",
        fontsize=8.0,
        color=SLATE_MID,
    )
    fig.savefig(out_png, dpi=160, facecolor=BG_CARD)
    plt.close(fig)
    optimize_png(out_png)


def make_social_exports(
    logo_square_png: Path,
    fig_paths: Dict[str, Path],
    social_dir: Path,
) -> List[Path]:
    """Generate 1200x627 (LinkedIn), 1600x900 (X), and 1080x1080 (square) social PNGs."""
    social_dir.mkdir(parents=True, exist_ok=True)
    written: List[Path] = []

    specs = [
        ("linkedin", 1200, 627),
        ("x", 1600, 900),
        ("square", 1080, 1080),
    ]

    # 1. Framed social variants of every figure (fit cleanly inside branded canvas)
    for key, src_png in fig_paths.items():
        src = Image.open(src_png).convert("RGB")
        for tag, w, h in specs:
            out = social_dir / f"fast-mesh-{key}-{w}x{h}-{tag}.png"
            canvas = Image.new("RGB", (w, h), (5, 56, 107))  # #05386B brand border
            # Subtle inner white card padding
            pad_x, pad_y = int(0.03 * w), int(0.04 * h)
            inner_w, inner_h = w - 2 * pad_x, h - 2 * pad_y
            card = Image.new("RGB", (inner_w, inner_h), (255, 255, 255))
            # Scale source image to fit inside card with small margin
            avail_w, avail_h = inner_w - 24, inner_h - 24
            scale = min(avail_w / src.width, avail_h / src.height)
            rw, rh = int(round(src.width * scale)), int(round(src.height * scale))
            resized = src.resize((rw, rh), Image.Resampling.LANCZOS)
            card.paste(resized, ((inner_w - rw) // 2, (inner_h - rh) // 2))
            canvas.paste(card, (pad_x, pad_y))
            canvas.save(out, format="PNG", optimize=True, compress_level=9)
            written.append(out)

    # 2. Launch announcement hero cards combining logo + real BaldEagle hero mesh + stats
    logo_img = Image.open(logo_square_png).convert("RGBA")
    hero_img = Image.open(fig_paths["hero"]).convert("RGB")
    for tag, w, h in specs:
        out = social_dir / f"fast-mesh-launch-{w}x{h}-{tag}.png"
        dpi = 100
        fig = plt.figure(figsize=(w / dpi, h / dpi), dpi=dpi, facecolor=NAVY)
        ax_bg = fig.add_axes([0, 0, 1, 1])
        ax_bg.axis("off")
        # Gradient background
        grad = np.linspace(0, 1, 256)[None, :]
        g_rgb = np.zeros((256, 256, 3))
        c0 = np.array([5, 56, 107]) / 255.0
        c1 = np.array([11, 147, 199]) / 255.0
        for c in range(3):
            g_rgb[:, :, c] = c0[c] * (1 - grad) + c1[c] * grad
        ax_bg.imshow(g_rgb, extent=[0, 1, 0, 1], aspect="auto", zorder=0)

        if tag == "square":
            # Stacked square layout: top banner with logo + title, middle hero mesh, bottom install/stats
            ax_logo = fig.add_axes([0.05, 0.77, 0.19, 0.19])
            ax_logo.imshow(logo_img)
            ax_logo.set_xticks([])
            ax_logo.set_yticks([])
            for sp in ax_logo.spines.values():
                sp.set_color("#5CDB95")
                sp.set_linewidth(1.8)
            fig.text(0.27, 0.905, "ras-commander-fast-mesh 0.1.0", fontsize=24, fontweight="bold", color="#FFFFFF")
            fig.text(0.27, 0.855, "Experimental Rust 2D Mesh Engine for HEC-RAS 7.x", fontsize=14.5, color="#8EE4AF", style="italic")
            fig.text(0.27, 0.805, "PyPI · crates.io · MIT License · Independent of HEC/USACE", fontsize=11.5, color="#E2E8F0")

            ax_m = fig.add_axes([0.05, 0.25, 0.90, 0.48])
            ax_m.imshow(hero_img)
            ax_m.set_xticks([])
            ax_m.set_yticks([])
            for sp in ax_m.spines.values():
                sp.set_color("#5CDB95")
                sp.set_linewidth(2.0)

            fig.text(
                0.5,
                0.175,
                "93/93 fixtures  ·  32/34 areas 15/15 (2 residuals)  ·  1.5M-cell eBFE 15/15  ·  22–25× vs. terrain-less 7.0.1",
                ha="center",
                fontsize=12.0,
                fontweight="bold",
                color="#FFFFFF",
            )
            fig.text(
                0.5,
                0.105,
                "pip install ras-commander-fast-mesh    |    cargo add ras-commander-fast-mesh",
                ha="center",
                fontsize=13.5,
                family="monospace",
                color="#5CDB95",
                bbox=dict(boxstyle="round,pad=0.45", facecolor="#021B36", edgecolor="#5CDB95", lw=1.4),
            )
            fig.text(
                0.5,
                0.035,
                "Experimental research software — validate per project with RasEngineQualification.validate_mesh() · Not official HEC software",
                ha="center",
                fontsize=9.5,
                color="#CBD5E1",
            )
        else:
            # Landscape layout (1200x627 LinkedIn & 1600x900 X)
            fs_scale = w / 1200.0
            ax_logo = fig.add_axes([0.035, 0.72, 0.13, 0.23])
            ax_logo.imshow(logo_img)
            ax_logo.set_xticks([])
            ax_logo.set_yticks([])
            for sp in ax_logo.spines.values():
                sp.set_color("#5CDB95")
                sp.set_linewidth(1.6)
            fig.text(0.18, 0.885, "ras-commander-fast-mesh 0.1.0", fontsize=22 * fs_scale, fontweight="bold", color="#FFFFFF")
            fig.text(0.18, 0.805, "Experimental Standalone Rust 2D Mesh Engine for HEC-RAS 7.x", fontsize=13.5 * fs_scale, color="#8EE4AF", style="italic")
            fig.text(0.18, 0.745, "Published on PyPI & crates.io · MIT License · Independent of HEC/USACE", fontsize=10.5 * fs_scale, color="#E2E8F0")

            ax_m = fig.add_axes([0.035, 0.17, 0.58, 0.51])
            ax_m.imshow(hero_img)
            ax_m.set_xticks([])
            ax_m.set_yticks([])
            for sp in ax_m.spines.values():
                sp.set_color("#5CDB95")
                sp.set_linewidth(2.0)

            # Right stats card
            ax_r = fig.add_axes([0.64, 0.17, 0.325, 0.51])
            ax_r.set_xlim(0, 1)
            ax_r.set_ylim(0, 1)
            ax_r.axis("off")
            ax_r.add_patch(
                FancyBboxPatch((0.02, 0.025), 0.96, 0.95, boxstyle="round,pad=0.015,rounding_size=0.04", facecolor="#021B36", edgecolor="#5CDB95", lw=1.6, alpha=0.92)
            )
            ax_r.text(0.07, 0.90, "v0.1.0 QUALIFICATION", fontsize=11 * fs_scale, fontweight="bold", color="#5CDB95")
            bullets = [
                "• 93 / 93 reference fixtures",
                "• 32 / 34 corpus areas 15/15\n  (2 residuals: 13/15, 11/15)",
                "• 1.5M-cell eBFE 15/15\n  (8.1 s @ 8 threads)",
                "• 142 RAS2025 parity controls",
                "• 22–25× vs. terrain-less 7.0.1",
                "• Native HEC-RAS stays default",
            ]
            yy = 0.77
            for b in bullets:
                ax_r.text(0.07, yy, b, fontsize=9.8 * fs_scale, color="#F8FAFC", va="top", linespacing=1.25)
                yy -= 0.16 if "\n" in b else 0.105

            fig.text(
                0.5,
                0.088,
                "pip install ras-commander-fast-mesh   |   cargo add ras-commander-fast-mesh   |   rascommander.info/ras/native-engine/#mesh-engine",
                ha="center",
                fontsize=10.4 * fs_scale,
                family="monospace",
                color="#5CDB95",
                bbox=dict(boxstyle="round,pad=0.38", facecolor="#021B36", edgecolor="#5CDB95", lw=1.2),
            )
            fig.text(
                0.5,
                0.024,
                "Experimental research software — not for regulatory or design use without independent review · Independent of HEC/USACE",
                ha="center",
                fontsize=8.6 * fs_scale,
                color="#CBD5E1",
            )

        fig.savefig(out, dpi=dpi, facecolor=NAVY)
        plt.close(fig)
        written.append(out)
    return written


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Generate fast-mesh logos, docs figures, and social PNGs.")
    parser.add_argument("--repo-root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--baldeagle-fm-hdf", type=Path, required=True)
    parser.add_argument("--baldeagle-ref-hdf", type=Path, required=True)
    parser.add_argument("--baldeagle-terrain-tif", type=Path, required=True)
    parser.add_argument("--muncie-fm-hdf", type=Path, required=True)
    parser.add_argument("--muncie-ref-hdf", type=Path, required=True)
    parser.add_argument("--muncie-terrain-tif", type=Path, required=True)
    parser.add_argument("--cummins-fm-hdf", type=Path, required=True)
    parser.add_argument("--cummins-ref-hdf", type=Path, required=True)
    parser.add_argument("--social-dir", type=Path, default=None)
    parser.add_argument("--preview-dir", type=Path, default=None)
    parser.add_argument("--cummins-candidate", type=int, default=3)
    args = parser.parse_args(argv)

    assets = args.repo_root / "docs/assets"
    fm_dir = assets / "fast-mesh"
    fm_dir.mkdir(parents=True, exist_ok=True)

    # 1. Logo family (SVG + 512 and 1024 PNGs) using real Muncie g02 breakline T-junction mesh paths
    logo_faces_d, logo_bl_d, logo_cells = extract_real_mesh_svg_paths(
        args.muncie_fm_hdf,
        args.muncie_ref_hdf,
        area_name="2D Interior Area",
        n_real_cells=5391,
        world_center=(409050.0, 1802410.0),
        world_half_w=220.0,
        svg_center=(225.0, 124.0),
        svg_half_w=100.0,
    )
    print(f"Logo real-mesh motif (Muncie g02 T-junction): ~{logo_cells} cells in emblem")
    logo_svg_path = assets / "ras-commander-fast-mesh_logo.svg"
    logo_svg_path.write_text(build_logo_svg(logo_faces_d, logo_bl_d, square=False), encoding="utf-8")
    square_svg = build_logo_svg(logo_faces_d, logo_bl_d, square=True)
    logo_512 = assets / "ras-commander-fast-mesh_logo_512.png"
    logo_1024 = assets / "ras-commander-fast-mesh_logo_1024.png"
    render_svg_to_png(square_svg, logo_512, 512, 512)
    render_svg_to_png(square_svg, logo_1024, 1024, 1024)

    # 2. Five docs figures from real 0.1.0 outputs & native HEC-RAS 7.0.1 HDFs
    fig_paths = {
        "hero": fm_dir / "fast-mesh-hero-baldeagle.png",
        "side-by-side": fm_dir / "fast-mesh-native-vs-fastmesh-muncie.png",
        "cummins-1p5m": fm_dir / "fast-mesh-scale-cummins-1p5m.png",
        "timing": fm_dir / "fast-mesh-timing-benchmark.png",
        "qualification": fm_dir / "fast-mesh-qualification-summary.png",
    }
    make_figure_1_hero(args.baldeagle_fm_hdf, args.baldeagle_ref_hdf, args.baldeagle_terrain_tif, fig_paths["hero"])
    make_figure_2_side_by_side(args.muncie_ref_hdf, args.muncie_fm_hdf, args.muncie_terrain_tif, fig_paths["side-by-side"])
    top_cummins = make_figure_3_cummins_scale(
        args.cummins_fm_hdf,
        args.cummins_ref_hdf,
        fig_paths["cummins-1p5m"],
        preview_dir=args.preview_dir,
        candidate_rank=args.cummins_candidate,
    )
    print("Top 3 objectively scored Cummins2D zoom windows:")
    for rank, cand in enumerate(top_cummins, 1):
        print(
            f"  #{rank}: score={cand['score']:.1f} center=({cand['cx']:.0f},{cand['cy']:.0f}) "
            f"cells={cand['n_cells']} min_ang={cand['worst_angle']:.1f}deg p05_ang={cand['p05_angle']:.1f}deg "
            f"min_iso={cand['worst_iso']:.2f} slivers={cand['sliver_pct']:.1f}% "
            f"faces={cand['mean_faces']:.2f} (max {cand['max_faces']})"
        )
    make_figure_4_timing(fig_paths["timing"])
    make_figure_5_qualification(fig_paths["qualification"])

    # Verify size budget (< 500 KB per committed docs image)
    committed = [logo_svg_path, logo_512, logo_1024, *fig_paths.values()]
    print("Committed docs images:")
    for p in committed:
        kb = p.stat().st_size / 1024.0
        print(f"  {p.relative_to(args.repo_root)}  ({kb:.1f} KB)")
        if kb > 500.0:
            raise SystemExit(f"Image exceeds 500 KB budget: {p} ({kb:.1f} KB)")

    if args.social_dir is not None:
        social = make_social_exports(logo_1024, fig_paths, args.social_dir)
        print(f"Social exports ({len(social)} files in {args.social_dir}):")
        for p in social:
            print(f"  {p.name}  ({p.stat().st_size / 1024.0:.1f} KB)")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
