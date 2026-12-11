"""Generate or verify the architecture figure used by the JOSS paper.

The figure is described as data (``figure_spec``) and drawn from that data, so
its content can be checked without re-rasterizing it.

Usage::

    python -B paper/architecture.py                 # re-render architecture.png
    python -B paper/architecture.py --check         # environment-independent check
    python -B paper/architecture.py --check-strict  # byte-for-byte re-render check

``--check`` passes on any operating system and Matplotlib version. It verifies
that ``architecture.png`` is a valid, non-empty PNG with the expected pixel
dimensions, and that the SHA-256 of the figure specification stored in the PNG
metadata matches the specification in this script. It therefore fails when the
script's boxes, labels, arrows, colors, or layout change without the figure
being re-rendered.

``--check-strict`` re-renders the figure and compares PNG bytes. Font
rasterization differs between operating systems, FreeType builds, and
Matplotlib releases, so it passes only in the environment that produced the
committed figure. That environment is recorded in the PNG's ``Environment``
metadata and printed when the check runs.
"""

import argparse
import hashlib
import json
import platform
import struct
import sys
import zlib
from pathlib import Path
from tempfile import TemporaryDirectory

import matplotlib

matplotlib.use("Agg")

import matplotlib.pyplot as plt
from matplotlib import ft2font
from matplotlib.patches import FancyArrowPatch, Rectangle


OUTPUT_PATH = Path(__file__).with_name("architecture.png")
FIGSIZE = (10.0, 7.6)
DPI = 300
EXPECTED_SIZE = (round(FIGSIZE[0] * DPI), round(FIGSIZE[1] * DPI))
SPEC_KEY = "Specification-SHA256"
ENV_KEY = "Environment"
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"

COLORS = {
    "ink": "#17202A",
    "muted": "#566573",
    "line": "#5D6D7E",
    "api": "#D6EAF8",
    "author": "#D5F5E3",
    "data": "#FCF3CF",
    "engine": "#FADBD8",
    "gate": "#E8DAEF",
    "white": "#FFFFFF",
}

RC_PARAMS = {
    "font.family": "DejaVu Sans",
    "font.size": 8,
    "figure.facecolor": COLORS["white"],
    "savefig.facecolor": COLORS["white"],
}


def _box(x, y, width, height, title, lines, color, *, title_size=9.5, body_size=7.8):
    return {
        "kind": "box",
        "xy": [x, y],
        "size": [width, height],
        "title": title,
        "lines": lines,
        "color": color,
        "title_size": title_size,
        "body_size": body_size,
    }


def _arrow(start, end, *, double=True):
    return {"kind": "arrow", "start": list(start), "end": list(end), "double": double}


def figure_spec():
    """Return the complete, JSON-serializable description of the figure."""
    elements = [
        {
            "kind": "text",
            "xy": [5, 8.02],
            "text": "ras-commander architecture",
            "fontsize": 15,
            "bold": True,
            "color": COLORS["ink"],
        },
        {
            "kind": "text",
            "xy": [5, 7.68],
            "text": "Five Python layers around native, reviewable HEC-RAS projects, "
            "with optional native engines behind a qualification gate",
            "fontsize": 8.5,
            "bold": False,
            "color": COLORS["muted"],
        },
        # Layer 1: project state, shared by every other layer.
        _box(
            0.30,
            6.45,
            9.40,
            0.95,
            "1  Project state",
            "RasPrj and init_ras_project()  |  plan, geometry, flow, boundary and map DataFrames\n"
            "static Ras* and Hdf* methods  |  structured return values and operational logging",
            COLORS["api"],
        ),
    ]

    # Layers 2-5 side by side.
    column_x = (0.30, 2.67, 5.04, 7.41)
    column_w = 2.29
    layer_y, layer_h = 3.70, 2.35
    columns = (
        (
            "2  Authoring",
            "RasPlan, RasGeometry\nRasUnsteady, RasSteady\nGeometry and land cover\n"
            "RasMap and terrain\nRasFixit repairs",
            COLORS["author"],
        ),
        (
            "3  Execution",
            "RasCmdr and RasPreprocess\nLocal parallel runs\nRasDocker (Wine + Linux)\n"
            "RasSlurm, RasApptainer\nRasRestart, RasControl (COM)",
            COLORS["api"],
        ),
        (
            "4  Results and analysis",
            "Hdf* results, RasDss\nRasFim inundation mapping\nRasCheck model checks\n"
            "HdfFluvialPluvial, benefits\nRasSubdomain\nRasBreakout1D, RasBreakout2D\n"
            "RasMonteCarlo, RasCalibrate",
            COLORS["data"],
        ),
        (
            "5  Data sources",
            "USGS observations\nAORC, MRMS, HRRR\nNOAA Atlas 14 storms\n"
            "Federal, state and county\nmodel catalogs",
            COLORS["data"],
        ),
    )
    for x, (title, lines, color) in zip(column_x, columns):
        elements.append(
            _box(x, layer_y, column_w, layer_h, title, lines, color, title_size=8.8, body_size=7.5)
        )
    for x in column_x:
        elements.append(_arrow((x + column_w / 2, 6.45), (x + column_w / 2, 6.05)))

    # Optional native engines behind the qualification gate.
    elements.append(
        _box(
            0.30,
            1.85,
            9.40,
            1.62,
            "Optional native Rust engines (separate, permissively licensed packages) "
            "behind a qualification gate",
            "fast-hdf (HDF5 reads), fast-dss (DSS6/DSS7 without Java), fast-map (2D depth and WSE rasters), "
            "fast-mesh (opt-in mesher)\n"
            "auto mode: a read the engine refuses falls back to h5py, Java or HEC-RAS\n"
            "RasEngineQualification compares engine output with HEC-RAS on the user's project "
            "before automatic use\n"
            "Experimental research engines, not for regulatory use and not HEC software: "
            "fast-preprocess, fast-unsteady",
            COLORS["gate"],
        )
    )
    for x in (column_x[1], column_x[2]):
        elements.append(_arrow((x + column_w / 2, 3.70), (x + column_w / 2, 3.47)))

    # Reference solver, project record, and external services.
    elements += [
        _box(
            0.30,
            0.15,
            3.00,
            1.40,
            "HEC-RAS (reference solver)",
            "Ras.exe and preprocessors\nLinux and container images\nHECRASController COM, RasMapperLib",
            COLORS["engine"],
        ),
        _box(
            3.50,
            0.15,
            3.00,
            1.40,
            "Native project record",
            ".prj, .p##, .g##, .u##, .f##\nHDF5, HEC-DSS and .rasmap\nTerrain and spatial resources",
            COLORS["engine"],
        ),
        _box(
            6.70,
            0.15,
            3.00,
            1.40,
            "External data services",
            "USGS water data\nNOAA precipitation products\nPublished model archives",
            COLORS["engine"],
        ),
    ]
    for x in (1.80, 5.00, 8.20):
        elements.append(_arrow((x, 1.85), (x, 1.55)))

    return {
        "figsize": list(FIGSIZE),
        "dpi": DPI,
        "xlim": [0, 10],
        "ylim": [0, 8.3],
        "subplots_adjust": {"left": 0.02, "right": 0.98, "bottom": 0.02, "top": 0.98},
        "rc_params": RC_PARAMS,
        "line_color": COLORS["line"],
        "elements": elements,
    }


def spec_sha256(spec):
    """Hash the canonical JSON form of a figure specification."""
    canonical = json.dumps(spec, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def environment():
    """Describe the rendering environment (versions only, no host identity)."""
    return (
        f"Python {platform.python_version()}; Matplotlib {matplotlib.__version__}; "
        f"FreeType {ft2font.__freetype_version__}; {platform.system()} {platform.release()}"
    )


def _draw_box(ax, element, line_color):
    """Draw a square-cornered layer box with a compact heading and body."""
    x, y = element["xy"]
    width, height = element["size"]
    ax.add_patch(
        Rectangle(
            (x, y),
            width,
            height,
            facecolor=element["color"],
            edgecolor=line_color,
            linewidth=1.1,
            zorder=2,
        )
    )
    ax.text(
        x + 0.18,
        y + height - 0.20,
        element["title"],
        ha="left",
        va="top",
        fontsize=element["title_size"],
        fontweight="bold",
        color=COLORS["ink"],
        zorder=3,
    )
    ax.text(
        x + 0.18,
        y + height - 0.55,
        element["lines"],
        ha="left",
        va="top",
        fontsize=element["body_size"],
        linespacing=1.35,
        color=COLORS["ink"],
        zorder=3,
    )


def _draw_arrow(ax, element, line_color):
    """Draw a connector behind the layer boxes."""
    ax.add_patch(
        FancyArrowPatch(
            tuple(element["start"]),
            tuple(element["end"]),
            arrowstyle="<->" if element["double"] else "->",
            mutation_scale=11,
            linewidth=1.1,
            color=line_color,
            zorder=1,
        )
    )


def _draw_text(ax, element):
    x, y = element["xy"]
    ax.text(
        x,
        y,
        element["text"],
        ha="center",
        va="center",
        fontsize=element["fontsize"],
        fontweight="bold" if element["bold"] else "normal",
        color=element["color"],
    )


def render(output_path):
    """Draw the figure from its specification at a fixed size and resolution."""
    spec = figure_spec()
    with plt.rc_context(spec["rc_params"]):
        fig, ax = plt.subplots(figsize=tuple(spec["figsize"]))
        fig.subplots_adjust(**spec["subplots_adjust"])
        ax.set_xlim(*spec["xlim"])
        ax.set_ylim(*spec["ylim"])
        ax.axis("off")
        for element in spec["elements"]:
            if element["kind"] == "box":
                _draw_box(ax, element, spec["line_color"])
            elif element["kind"] == "arrow":
                _draw_arrow(ax, element, spec["line_color"])
            else:
                _draw_text(ax, element)
        fig.savefig(
            output_path,
            dpi=spec["dpi"],
            metadata={
                "Software": "ras-commander paper/architecture.py",
                SPEC_KEY: spec_sha256(spec),
                ENV_KEY: environment(),
            },
        )
        plt.close(fig)


def read_png(path):
    """Return ((width, height), text metadata) after validating the PNG structure."""
    data = path.read_bytes()
    if not data.startswith(PNG_SIGNATURE):
        raise RuntimeError(f"{path.name} is not a PNG file")
    position = len(PNG_SIGNATURE)
    size = None
    text = {}
    saw_idat = saw_iend = False
    while position + 8 <= len(data):
        length, kind = struct.unpack(">I4s", data[position : position + 8])
        body = data[position + 8 : position + 8 + length]
        crc = data[position + 8 + length : position + 12 + length]
        if len(body) != length or len(crc) != 4:
            raise RuntimeError(f"{path.name} is truncated in chunk {kind!r}")
        if struct.unpack(">I", crc)[0] != zlib.crc32(kind + body) & 0xFFFFFFFF:
            raise RuntimeError(f"{path.name} has a bad CRC in chunk {kind!r}")
        if kind == b"IHDR":
            size = struct.unpack(">II", body[:8])
        elif kind == b"IDAT":
            saw_idat = True
        elif kind == b"tEXt":
            key, _, value = body.partition(b"\0")
            text[key.decode("latin-1")] = value.decode("latin-1")
        elif kind == b"iTXt":
            key, _, rest = body.partition(b"\0")
            compressed, rest = rest[0], rest[2:]
            _, _, rest = rest.partition(b"\0")  # language tag
            _, _, value = rest.partition(b"\0")  # translated keyword
            if compressed:
                value = zlib.decompress(value)
            text[key.decode("latin-1")] = value.decode("utf-8")
        elif kind == b"IEND":
            saw_iend = True
            break
        position += 12 + length
    if size is None or not saw_idat or not saw_iend:
        raise RuntimeError(f"{path.name} is missing IHDR, IDAT, or IEND")
    return size, text


def check_committed_figure():
    """Environment-independent check: valid PNG, expected size, current specification."""
    if not OUTPUT_PATH.exists():
        raise FileNotFoundError(f"Missing committed figure: {OUTPUT_PATH}")
    size, text = read_png(OUTPUT_PATH)
    if size != EXPECTED_SIZE:
        raise RuntimeError(f"{OUTPUT_PATH.name} is {size[0]}x{size[1]}, expected {EXPECTED_SIZE[0]}x{EXPECTED_SIZE[1]}")
    expected = spec_sha256(figure_spec())
    recorded = text.get(SPEC_KEY)
    if recorded != expected:
        raise RuntimeError(
            f"{OUTPUT_PATH.name} is stale: it records specification {recorded}, but "
            f"architecture.py describes {expected}. Re-run python -B paper/architecture.py."
        )
    print(
        f"OK: {OUTPUT_PATH.name} is a valid {size[0]}x{size[1]} PNG rendered from the "
        f"current specification ({expected[:12]}); rendered with {text.get(ENV_KEY, 'unknown')}"
    )


def check_strict():
    """Re-render and require byte identity (same producing environment only)."""
    check_committed_figure()
    _, text = read_png(OUTPUT_PATH)
    with TemporaryDirectory() as temp_dir:
        candidate = Path(temp_dir) / OUTPUT_PATH.name
        render(candidate)
        if candidate.read_bytes() != OUTPUT_PATH.read_bytes():
            raise RuntimeError(
                f"{OUTPUT_PATH.name} is not byte-identical to a fresh render. It was "
                f"produced with {text.get(ENV_KEY, 'unknown')}; this environment is "
                f"{environment()}. Use --check for an environment-independent check."
            )
    print(f"OK: {OUTPUT_PATH.name} is byte-identical to a fresh render")


def main():
    """Parse command-line options and generate or verify the figure."""
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--check",
        action="store_true",
        help="verify architecture.png is a valid PNG rendered from the current specification",
    )
    group.add_argument(
        "--check-strict",
        action="store_true",
        help="also re-render and require byte identity (producing environment only)",
    )
    args = parser.parse_args()
    try:
        if args.check:
            check_committed_figure()
        elif args.check_strict:
            check_strict()
        else:
            render(OUTPUT_PATH)
    except (OSError, RuntimeError) as error:
        print(f"FAIL: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
