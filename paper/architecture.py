"""Generate or verify the deterministic architecture figure used by JOSS."""

import argparse
import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory

import matplotlib

matplotlib.use("Agg")

import matplotlib.pyplot as plt
from matplotlib.patches import FancyArrowPatch, Rectangle


OUTPUT_PATH = Path(__file__).with_name("architecture.png")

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


def add_box(ax, x, y, width, height, title, lines, color, *, title_size=9.5, body_size=7.8):
    """Draw a square-cornered layer box with a compact heading and body."""
    ax.add_patch(
        Rectangle(
            (x, y),
            width,
            height,
            facecolor=color,
            edgecolor=COLORS["line"],
            linewidth=1.1,
            zorder=2,
        )
    )
    ax.text(
        x + 0.18,
        y + height - 0.20,
        title,
        ha="left",
        va="top",
        fontsize=title_size,
        fontweight="bold",
        color=COLORS["ink"],
        zorder=3,
    )
    ax.text(
        x + 0.18,
        y + height - 0.55,
        lines,
        ha="left",
        va="top",
        fontsize=body_size,
        linespacing=1.35,
        color=COLORS["ink"],
        zorder=3,
    )


def add_arrow(ax, start, end, *, double=False):
    """Draw a connector behind the layer boxes."""
    style = "<->" if double else "->"
    ax.add_patch(
        FancyArrowPatch(
            start,
            end,
            arrowstyle=style,
            mutation_scale=11,
            linewidth=1.1,
            color=COLORS["line"],
            zorder=1,
        )
    )


def render(output_path):
    """Build the five-layer architecture diagram at a fixed size and resolution."""
    plt.rcParams.update(
        {
            "font.family": "DejaVu Sans",
            "font.size": 8,
            "figure.facecolor": COLORS["white"],
            "savefig.facecolor": COLORS["white"],
        }
    )

    fig, ax = plt.subplots(figsize=(10.0, 7.6))
    fig.subplots_adjust(left=0.02, right=0.98, bottom=0.02, top=0.98)
    ax.set_xlim(0, 10)
    ax.set_ylim(0, 8.3)
    ax.axis("off")

    ax.text(
        5,
        8.02,
        "ras-commander architecture",
        ha="center",
        va="center",
        fontsize=15,
        fontweight="bold",
        color=COLORS["ink"],
    )
    ax.text(
        5,
        7.68,
        "Five Python layers around native, reviewable HEC-RAS projects, "
        "with optional native engines behind a qualification gate",
        ha="center",
        va="center",
        fontsize=8.5,
        color=COLORS["muted"],
    )

    # Layer 1: project state, shared by every other layer.
    add_box(
        ax,
        0.30,
        6.45,
        9.40,
        0.95,
        "1  Project state",
        "RasPrj and init_ras_project()  |  plan, geometry, flow, boundary and map DataFrames\n"
        "static Ras* and Hdf* methods  |  structured return values and operational logging",
        COLORS["api"],
    )

    # Layers 2-5 side by side.
    column_x = (0.30, 2.67, 5.04, 7.41)
    column_w = 2.29
    layer_y, layer_h = 3.70, 2.35
    add_box(
        ax,
        column_x[0],
        layer_y,
        column_w,
        layer_h,
        "2  Authoring",
        "RasPlan, RasGeometry\nRasUnsteady, RasSteady\nGeometry and land cover\n"
        "RasMap and terrain\nRasFixit repairs",
        COLORS["author"],
        title_size=8.8,
        body_size=7.5,
    )
    add_box(
        ax,
        column_x[1],
        layer_y,
        column_w,
        layer_h,
        "3  Execution",
        "RasCmdr and RasPreprocess\nLocal parallel runs\nRasDocker (Wine + Linux)\n"
        "RasSlurm, RasApptainer\nRasRestart, RasControl (COM)",
        COLORS["api"],
        title_size=8.8,
        body_size=7.5,
    )
    add_box(
        ax,
        column_x[2],
        layer_y,
        column_w,
        layer_h,
        "4  Results and analysis",
        "Hdf* results, RasDss\nRasFim inundation mapping\nRasCheck model checks\n"
        "HdfFluvialPluvial, benefits\nRasSubdomain\nRasBreakout1D, RasBreakout2D\n"
        "RasMonteCarlo, RasCalibrate",
        COLORS["data"],
        title_size=8.8,
        body_size=7.5,
    )
    add_box(
        ax,
        column_x[3],
        layer_y,
        column_w,
        layer_h,
        "5  Data sources",
        "USGS observations\nAORC, MRMS, HRRR\nNOAA Atlas 14 storms\n"
        "Federal, state and county\nmodel catalogs",
        COLORS["data"],
        title_size=8.8,
        body_size=7.5,
    )

    for x in column_x:
        add_arrow(ax, (x + column_w / 2, 6.45), (x + column_w / 2, 6.05), double=True)

    # Optional native engines behind the qualification gate.
    add_box(
        ax,
        0.30,
        1.85,
        9.40,
        1.62,
        "Optional native Rust engines (separate MIT packages) behind a qualification gate",
        "fast-hdf (HDF5 reads), fast-dss (DSS6/DSS7 without Java), fast-map (2D depth and WSE rasters), "
        "fast-mesh (opt-in mesher)\n"
        "auto mode: a read the engine refuses falls back to h5py, Java or HEC-RAS\n"
        "RasEngineQualification compares engine output with HEC-RAS on the user's project "
        "before automatic use\n"
        "Experimental research engines, not for regulatory use and not HEC software: "
        "fast-preprocess, fast-unsteady",
        COLORS["gate"],
    )
    add_arrow(ax, (column_x[1] + column_w / 2, 3.70), (column_x[1] + column_w / 2, 3.47), double=True)
    add_arrow(ax, (column_x[2] + column_w / 2, 3.70), (column_x[2] + column_w / 2, 3.47), double=True)

    # Reference solver, project record, and external services.
    add_box(
        ax,
        0.30,
        0.15,
        3.00,
        1.40,
        "HEC-RAS (reference solver)",
        "Ras.exe and preprocessors\nLinux and container images\nHECRASController COM, RasMapperLib",
        COLORS["engine"],
    )
    add_box(
        ax,
        3.50,
        0.15,
        3.00,
        1.40,
        "Native project record",
        ".prj, .p##, .g##, .u##, .f##\nHDF5, HEC-DSS and .rasmap\nTerrain and spatial resources",
        COLORS["engine"],
    )
    add_box(
        ax,
        6.70,
        0.15,
        3.00,
        1.40,
        "External data services",
        "USGS water data\nNOAA precipitation products\nPublished model archives",
        COLORS["engine"],
    )
    add_arrow(ax, (1.80, 1.85), (1.80, 1.55), double=True)
    add_arrow(ax, (5.00, 1.85), (5.00, 1.55), double=True)
    add_arrow(ax, (8.20, 1.85), (8.20, 1.55), double=True)

    fig.savefig(
        output_path,
        dpi=300,
        metadata={"Software": "ras-commander paper/architecture.py"},
    )
    plt.close(fig)


def sha256(path):
    """Return the SHA-256 digest of a generated artifact."""
    return hashlib.sha256(path.read_bytes()).hexdigest()


def check_committed_figure():
    """Re-render and fail if the committed figure is not reproducible."""
    if not OUTPUT_PATH.exists():
        raise FileNotFoundError(f"Missing committed figure: {OUTPUT_PATH}")
    with TemporaryDirectory() as temp_dir:
        candidate = Path(temp_dir) / OUTPUT_PATH.name
        render(candidate)
        if candidate.read_bytes() != OUTPUT_PATH.read_bytes():
            raise RuntimeError(
                "architecture.png is stale or was generated in a different "
                f"environment (expected {sha256(OUTPUT_PATH)}, "
                f"rendered {sha256(candidate)})"
            )


def main():
    """Parse command-line options and generate or verify the figure."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check",
        action="store_true",
        help="verify that architecture.png matches a fresh render",
    )
    args = parser.parse_args()
    if args.check:
        check_committed_figure()
    else:
        render(OUTPUT_PATH)


if __name__ == "__main__":
    main()
