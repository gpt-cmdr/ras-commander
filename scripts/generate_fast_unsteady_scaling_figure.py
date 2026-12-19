"""Four-panel fast-unsteady thread-scaling and peak-memory figure (style of the fast-mesh figure).

Usage:
    python scripts/generate_fast_unsteady_scaling_figure.py \
        docs/assets/fast-unsteady/fast-unsteady-thread-scaling.json \
        docs/assets/fast-unsteady/fast-unsteady-thread-scaling.png \
        --meta docs/assets/fast-unsteady/fast-unsteady-thread-scaling-meta.json [--social-dir DIR]

The summary JSON holds the measured medians (n = 5 interleaved runs after a discarded warm-up) of
the 2026-12-04 benchmark of fast-unsteady 0.1.1-exp against HEC-RAS 7.0.2 on the nine qualified
parity cases; the full protocol is in the fast-unsteady repository,
docs/benchmarks/2026-12-04-thread-scaling.md.

A. SWE-ELM wall time vs --threads (log), with HEC-RAS 7.0.2 unsteady time at matched cores.
B. Speedup over HEC-RAS 7.0.2 at one fast-unsteady thread, every case (bars: against HEC-RAS at
   its default core setting; diamonds: against HEC-RAS on one core). Unsteady computation time
   recorded by HEC-RAS is the reference, so start-up and post-processing are not counted for it.
C. Parallel efficiency T1/(p*Tp) for SWE-ELM (fast-unsteady threads, HEC-RAS cores).
D. Peak working set per case: fast-unsteady (one thread) and the HEC-RAS process tree.
"""
import argparse
import textwrap
import json
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.lines as mlines
import matplotlib.patches as mpatches
import matplotlib.pyplot as plt
import matplotlib.ticker as mticker
from PIL import Image

NAVY = "#05386B"
SLATE_DARK = "#1E293B"
SLATE_MID = "#475569"
SLATE_MUTED = "#64748B"
GRID_COLOR = "#E2E8F0"
BORDER_COLOR = "#CBD5E1"
BG_CARD = "#FFFFFF"
BG_SUBTLE = "#F8FAFC"
THREADS = [1, 2, 4, 6, 8]
MKL_C, FAER_C, HEC_C = "#0B93C7", "#C84B14", "#475569"

CASES = [  # id, label (size)
    ("fd-jh04", "JunctionHydraulics p04 · 1D FD · 12 XS"),
    ("fd-canal", "Canal p01 · 1D FD · 775 XS"),
    ("fv-mixed", "MixedFlow p02 · 1D FV · 153 XS"),
    ("dw-chippewa", "Chippewa p02 · 2D DW · 354 cells"),
    ("swe-chippewa", "Chippewa p02 · 2D SWE-ELM · 354 cells"),
    ("dw-be19", "BaldEagle p19 · 2D DW · 3,439 cells"),
    ("swe-be19", "BaldEagle p19 · 2D SWE-ELM · 3,439 cells"),
    ("dw-be18", "BaldEagle p18 · 2D DW, 2 areas · 4,425 cells"),
    ("dw-mu03active", "Muncie p03 · 1D FD + 2D DW · 5,391 cells"),
]
SWE = [("swe-chippewa", "Chippewa SWE (354 cells)", "o"), ("swe-be19", "BaldEagle p19 SWE (3,439 cells)", "s")]


def style(ax, fs, threads_axis=True):
    ax.set_facecolor(BG_SUBTLE)
    ax.grid(True, which="major", color=GRID_COLOR, linewidth=0.8, zorder=0)
    if threads_axis:
        ax.set_xticks(THREADS)
        ax.set_xticklabels([str(t) for t in THREADS], fontsize=9 * fs, color=SLATE_DARK)
    ax.tick_params(axis="both", labelsize=8.6 * fs, colors=SLATE_DARK)
    for sp in ax.spines.values():
        sp.set_color(BORDER_COLOR)


def title(ax, text, fs):
    ax.set_title(text, fontsize=10.2 * fs, fontweight="bold", color=NAVY, loc="left", pad=7)


def render(summary, meta, out, figsize, dpi, fs, mode):
    rows = summary["rows"]
    idx = {(r["case"], r["kind"], r["solver"], r["threads"]): r for r in rows}
    plt.rcParams.update({"font.family": "DejaVu Sans", "axes.edgecolor": BORDER_COLOR, "figure.facecolor": BG_CARD})
    fig = plt.figure(figsize=figsize, dpi=dpi, facecolor=BG_CARD)
    lay = {"docs": (0.83, 0.12, 0.40, 0.42, 0.06), "linkedin": (0.80, 0.14, 0.50, 0.45, 0.06),
           "x": (0.81, 0.13, 0.45, 0.42, 0.06), "square": (0.84, 0.11, 0.45, 0.62, 0.07)}[mode]
    top, bottom, hspace, wspace, left = lay
    gs = fig.add_gridspec(2, 2, left=left, right=0.985, top=top, bottom=bottom, hspace=hspace, wspace=wspace)
    ax_t, ax_s, ax_e, ax_m = (fig.add_subplot(gs[i, j]) for i, j in ((0, 0), (0, 1), (1, 0), (1, 1)))
    fig.text(0.02, 0.975, meta.get("title", "fast-unsteady thread scaling and peak memory"),
             fontsize=14.2 * fs, fontweight="bold", color=NAVY, va="top")
    fig.text(0.02, 0.935, meta.get("subtitle", ""), fontsize=9.0 * fs, color=SLATE_MID, va="top")
    handles = [mlines.Line2D([], [], color=MKL_C, lw=2, label="fast-unsteady --solver mkl (default)"),
               mlines.Line2D([], [], color=FAER_C, lw=2, ls="--", label="fast-unsteady --solver faer"),
               mlines.Line2D([], [], color=HEC_C, lw=1.6, ls=":", marker="x", label="HEC-RAS 7.0.2 (unsteady computation)")]
    handles += [mlines.Line2D([], [], color=SLATE_DARK, marker=m, lw=0, label=l) for _, l, m in SWE]
    fig.legend(handles=handles, loc="upper center", bbox_to_anchor=(0.5, 0.905), ncol=3 if mode != "square" else 2,
               frameon=True, facecolor=BG_SUBTLE, edgecolor=BORDER_COLOR, fontsize=8.2 * fs)

    # A. SWE wall time vs threads
    style(ax_t, fs)
    ax_t.set_yscale("log")
    for cid, _, mk in SWE:
        for solver, col, ls in (("mkl", MKL_C, "-"), ("faer", FAER_C, "--")):
            pts = [(t, idx[(cid, "fu", solver, t)]) for t in THREADS if (cid, "fu", solver, t) in idx]
            if not pts:
                continue
            xs = [t for t, _ in pts]
            ax_t.plot(xs, [r["wall"]["median"] for _, r in pts], color=col, ls=ls, marker=mk, lw=2, ms=5.5, zorder=4)
            ax_t.fill_between(xs, [r["wall"]["min"] for _, r in pts], [r["wall"]["max"] for _, r in pts], color=col, alpha=0.15)
        hp = []
        for c in THREADS:
            key = (cid, "hec", "default", 0 if c == 8 else c)
            if key in idx:
                hp.append((c, idx[key]["unsteady"]["median"]))
        if hp:
            ax_t.plot([c for c, _ in hp], [v for _, v in hp], color=HEC_C, ls=":", marker="x", lw=1.6, ms=6, zorder=3)
    ax_t.yaxis.set_major_formatter(mticker.FuncFormatter(lambda v, _: f"{v:g}"))
    title(ax_t, "A. SWE-ELM wall time vs threads (HEC-RAS: cores; 8 = default)", fs)
    ax_t.set_xlabel("--threads (HEC-RAS: cores)", fontsize=8.6 * fs, color=SLATE_DARK)
    ax_t.set_ylabel("Seconds (log)", fontsize=8.6 * fs, color=SLATE_DARK)

    # B. speedup at one thread, every case
    style(ax_s, fs, threads_axis=False)
    labels, y = [], 0
    for cid, label in CASES:
        for solver, col in (("default", MKL_C), ("mkl", MKL_C), ("faer", FAER_C)):
            r = idx.get((cid, "fu", solver, 1))
            if not r or "speedup_vs_hec_unsteady_default" not in r:
                continue
            ax_s.barh(y, r["speedup_vs_hec_unsteady_default"], color=col, height=0.72, zorder=3)
            ax_s.plot(r["speedup_vs_hec_unsteady_best"], y, marker="D", color=SLATE_DARK, ms=4.2, zorder=4, lw=0)
            ax_s.text(r["speedup_vs_hec_unsteady_default"], y, f" {r['speedup_vs_hec_unsteady_default']:.1f}×",
                      va="center", fontsize=6.9 * fs, color=SLATE_DARK)
            labels.append((y, f"{label}{'' if solver in ('default', 'mkl') else ' · faer'}"))
            y += 1
        y += 0.35
    ax_s.set_yticks([p for p, _ in labels])
    ax_s.set_yticklabels([l for _, l in labels], fontsize=(6.4 if mode != "docs" else 6.9) * fs)
    ax_s.invert_yaxis()
    ax_s.set_xscale("log")
    ax_s.xaxis.set_major_formatter(mticker.FuncFormatter(lambda v, _: f"{v:g}×"))
    ax_s.axvline(1, color=SLATE_MUTED, lw=1, zorder=2)
    title(ax_s, "B. Speedup at one thread (◆ = vs HEC-RAS best cores)" if mode == "square" else "B. Speedup at one thread (◆ = vs HEC-RAS at its best core count)", fs)
    ax_s.set_xlabel("Bars: HEC-RAS unsteady time at default cores / fast-unsteady wall time (log)", fontsize=8.0 * fs, color=SLATE_DARK)

    # C. efficiency
    style(ax_e, fs)
    ax_e.axhline(100, color=SLATE_MUTED, lw=1.1, ls="-.", zorder=2)
    for cid, _, mk in SWE:
        for solver, col, ls in (("mkl", MKL_C, "-"), ("faer", FAER_C, "--")):
            pts = [(t, idx[(cid, "fu", solver, t)].get("efficiency")) for t in THREADS if (cid, "fu", solver, t) in idx]
            if pts:
                ax_e.plot([t for t, _ in pts], [100 * e for _, e in pts], color=col, ls=ls, marker=mk, lw=2, ms=5.5, zorder=4)
        hp = [(c, idx[(cid, "hec", "default", c)].get("efficiency")) for c in (1, 2, 4, 6) if (cid, "hec", "default", c) in idx]
        if hp:
            ax_e.plot([c for c, _ in hp], [100 * e for _, e in hp], color=HEC_C, ls=":", marker="x", lw=1.6, ms=6, zorder=3)
    ax_e.set_ylim(0, 115)
    title(ax_e, "C. Parallel efficiency T1/(p·Tp), SWE-ELM (dash-dot = ideal)", fs)
    ax_e.set_xlabel("--threads (HEC-RAS: cores)", fontsize=8.6 * fs, color=SLATE_DARK)
    ax_e.set_ylabel("Efficiency (%)", fontsize=8.6 * fs, color=SLATE_DARK)

    # D. peak memory
    style(ax_m, fs, threads_axis=False)
    labels, y = [], 0
    for cid, label in CASES:
        fu = idx.get((cid, "fu", "mkl", 1)) or idx.get((cid, "fu", "default", 1))
        fa = idx.get((cid, "fu", "faer", 1))
        hec = idx.get((cid, "hec", "default", 0))
        if not fu or not hec:
            continue
        ax_m.barh(y - 0.27, fu["peak_mib"], height=0.26, color=MKL_C, zorder=3)
        if fa:
            ax_m.barh(y, fa["peak_mib"], height=0.26, color=FAER_C, zorder=3)
        ax_m.barh(y + 0.27, hec["peak_mib"], height=0.26, color=HEC_C, zorder=3)
        ax_m.text(hec["peak_mib"], y + 0.27, f" {hec['peak_mib']:,.0f}", va="center", fontsize=6.4 * fs, color=SLATE_MID)
        ax_m.text(fu["peak_mib"], y - 0.27, f" {fu['peak_mib']:,.0f}", va="center", fontsize=6.4 * fs, color=MKL_C)
        labels.append((y, label.split(" · ")[0] + " · " + label.split(" · ")[1]))
        y += 1
    ax_m.set_yticks([p for p, _ in labels])
    ax_m.set_yticklabels([l for _, l in labels], fontsize=(6.4 if mode != "docs" else 6.9) * fs)
    ax_m.invert_yaxis()
    ax_m.set_xscale("log")
    ax_m.xaxis.set_major_formatter(mticker.FuncFormatter(lambda v, _: f"{v:g}"))
    ax_m.legend(handles=[mpatches.Patch(color=MKL_C, label="fast-unsteady (mkl)"), mpatches.Patch(color=FAER_C, label="fast-unsteady (faer)"),
                         mpatches.Patch(color=HEC_C, label="HEC-RAS 7.0.2 process tree")],
                loc="upper center", bbox_to_anchor=(0.5, -0.13), ncol=3, fontsize=6.8 * fs, frameon=True,
                facecolor=BG_CARD, edgecolor=BORDER_COLOR)
    title(ax_m, "D. Peak working set at one thread (MiB, log)", fs)


    width = {"docs": 230, "linkedin": 215, "x": 265, "square": 190}[mode]
    footer = "\n".join(textwrap.fill(line, width) for line in meta.get("footer", "").split("\n"))
    fig.text(0.02, 0.008, footer, fontsize=(6.6 if mode != "docs" else 7.0) * fs, color=SLATE_MUTED,
             va="bottom", ha="left", linespacing=1.35)
    out.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out, dpi=dpi, facecolor=BG_CARD)
    plt.close(fig)
    Image.open(out).save(out, format="PNG", optimize=True, compress_level=9)
    return Image.open(out).size, out.stat().st_size


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("summary")
    ap.add_argument("docs_png")
    ap.add_argument("--social-dir")
    ap.add_argument("--meta")
    a = ap.parse_args()
    summary = json.loads(Path(a.summary).read_text(encoding="utf-8"))
    meta = json.loads(Path(a.meta).read_text(encoding="utf-8")) if a.meta else {}
    size, nbytes = render(summary, meta, Path(a.docs_png), (14.0, 10.0), 105, 1.0, "docs")
    print(f"docs {size} {nbytes / 1024:.0f} KB")
    if a.social_dir:
        d = Path(a.social_dir)
        for name, figsize, dpi, fs, mode in (("1200x627", (12.0, 6.27), 100, 0.78, "linkedin"),
                                             ("1600x900", (16.0, 9.0), 100, 0.98, "x"),
                                             ("1080x1080", (10.8, 10.8), 100, 0.82, "square")):
            size, nbytes = render(summary, meta, d / f"fast-unsteady-thread-scaling-{name}.png", figsize, dpi, fs, mode)
            print(f"{name} {size} {nbytes / 1024:.0f} KB")


if __name__ == "__main__":
    main()
