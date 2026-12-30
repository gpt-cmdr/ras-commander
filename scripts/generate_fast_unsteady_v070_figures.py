"""Rebuild the website figures from FloodProofs 475c7cb8 without network access.

    python scripts/generate_fast_unsteady_v070_figures.py DATA [--previews DIR]

DATA is papers/multi_storm_ensemble_batched_engine/data in that checkout.
Use Matplotlib 3.10.8 for byte-stable SVG paths and PNGs. No solver is run.
"""

import argparse
import csv
import hashlib
import io
import json
import math
import shutil
from decimal import ROUND_HALF_UP, Decimal
from itertools import combinations
from pathlib import Path
from statistics import mean

import matplotlib as mpl

mpl.use("Agg")
from matplotlib import pyplot as plt
from matplotlib.patches import FancyBboxPatch, Rectangle

SOURCE = "475c7cb88d95f0af3c3d5818ae155b05cb5a842e"
ASSETS = Path(__file__).resolve().parents[1] / "docs/assets/fast-unsteady"
# Hash each stem, newline and LF-normalized file in order. See SHA256SUMS.txt
# in the source paper for the individual file hashes.
FILES = [
    "convergence", "cpu", "dss", "guadalupe", "midg02_batches", "midg02_campaign",
    "midg02_native", "mode1", "mode2", "mode2_areas", "mode2_pairs", "native", "single_storm",
]
DIGEST = "4bc71a0610586092fabb0faa04edb0ae094ca4f43491b653d395cb23f15ccf64"
GUAD = "guad-dw-20m"
EDIT = GUAD + "-nodeidx1"
FOCUS = {
    "kz-swe-2s-30m": "Kalamazoo SWE",
    "mid-swe-2s-36m": "MIDG02 SWE",
    "gal-swe-1s-6m": "Galveston SWE",
    "cum-swe-2s-10m": "Cummins SWE",
    GUAD: "Guadalupe DW · original",
    EDIT: "Guadalupe DW · 152 outlets",
}
LTS = {
    "tuolumne_25k": "Tuolumne",
    "kalamazoo_48k": "Kalamazoo · dry start",
    "midg02_508k_rain": "MIDG02 · rain",
    "midg02_508k_flow_nd": "MIDG02 · flow",
    "galveston_534k": "Galveston",
    "cummins_151m": "Cummins",
    "guadalupe_537m_10areas_flow_nd": "Guadalupe · 10 areas",
}
PLATFORMS = {"native": "Native", "cpu": "CPU", "a10": "A10", "a100": "A100"}


def read_data(directory):
    digest = hashlib.sha256()
    tables = {}
    for name in FILES:
        contents = (directory / f"{name}.csv").read_text(encoding="utf-8")
        digest.update((name + "\n" + contents).encode())
        tables[name] = list(csv.DictReader(io.StringIO(contents)))
    if digest.hexdigest() != DIGEST:
        raise ValueError(f"Expected the public CSVs from {SOURCE}, got {digest.hexdigest()}")
    return tables


def subset(rows, **criteria):
    return [r for r in rows if all(r[k] == v for k, v in criteria.items())]


def average(rows, field):
    return mean(float(r[field]) for r in rows)


def wins(rows):
    return f"{sum(rows)}/{len(rows)}"


def single_plans(data):
    """Match process rows to the paper's populations, including the separate edit."""
    plans = {}
    groups = {"one_core": [], "eight_original": [], "eight_all": []}
    for case in data["single_storm"]:
        key, cores = case["case"], case["cores"]
        if cores not in ("1", "8"):
            continue
        native = [r for r in subset(data["native"], case=key, cores=cores)
                  if not r["tag"].startswith("native-")]
        cpu = subset(data["cpu"], case=key, cores=cores, follow_ras_exactly="False",
                     solver_requested="faer" if case["shipped_default_solver"] == "faer" else "default",
                     cn_loss_mode="windows (default)")
        for rows, prefix in [(native, "native702"), (cpu, "cpu")]:
            if (len(rows) != int(case[prefix + "_runs"]) or
                    abs(average(rows, "wall_s") - float(case[prefix + "_wall_s"])) > 0.00051):
                raise ValueError(f"Unexpected repeat membership for {key}, {cores} cores")
        scores = [average(native, a) > average(cpu, b) for a, b in
                  [("init_s", "setup_s"), ("time_loop_s", "loop_s"), ("wall_s", "wall_s")]]
        if cores == "1":
            groups["one_core"].append(scores)
            continue
        if key != EDIT:
            groups["eight_original"].append(scores)
        groups["eight_all"].append(scores)

        runs = {"native": native, "cpu": cpu}
        for card in ("a10", "a100"):
            gpu = subset(data["mode1"], case=key, group="corpus", card=card)
            if gpu:
                runs[card] = gpu
        plan = plans[key] = {"cells": int(case["cells"]), "runs": {}}
        for platform, rows in runs.items():
            ref = platform == "native"
            wall = average(rows, "wall_s")
            result = plan["runs"][platform] = {"wall_s": wall}
            if key in FOCUS:
                result.update(setup_s=average(rows, "init_s" if ref else "setup_s"),
                              loop_s=average(rows, "time_loop_s" if ref else "loop_s"))
            if ref:
                continue
            result["speedup"] = average(native, "wall_s") / wall
            if platform == "cpu":
                graded, = [r for r in rows if r["stage_grade_vs_oci_compact"]]
                result["stage_pass"] = graded["stage_grade_vs_oci_compact"] == "L2"
            else:
                result["stage_pass"] = rows[0]["grade_verdict"] == "L2_STAGE_PASS"
                if key in (GUAD, EDIT):
                    result["max_stage_ft"] = float(rows[0]["ts_max_ft"])
    return plans, {k: dict(zip(("setup", "loop", "wall"), map(wins, zip(*v))))
                   for k, v in groups.items()}


def campaign(data):
    """Calculate serial-equivalent estimates and reproduce the paper's rounding."""
    batch = data["midg02_batches"]
    result = {}
    count = sum(int(r["storms"]) for r in subset(batch, card="a10"))
    for record in sorted(data["midg02_campaign"], key=lambda r: r["platform"] != "native"):
        key = record["platform"]
        rows = data["midg02_native"] if key == "native" else subset(batch, card=key)
        n = sum(int(r.get("storms", 1)) for r in rows)
        hours = sum(float(r["wall_s"]) for r in rows) * count / n / 3600
        price = float(record["usd_per_h"])
        item = result[key] = {
            "measured": n, "basis": record["basis"], "hours": hours, "usd_per_h": price,
            "cost": round(hours * price, 2), "storms_per_h": round(count / hours, 2),
        }
        if key != "native":
            item.update(batch_s=[float(r["wall_s"]) for r in rows],
                        peak_gib=max(float(r["peak_vram_mib"]) for r in rows) / 1024,
                        time_ratio=round(round(result["native"]["hours"], 1) / hours, 2),
                        cost_ratio=round(result["native"]["cost"] / item["cost"], 2))
            for field in ("time_ratio", "cost_ratio"):
                if item[field] != float(record[field]):
                    raise ValueError(f"Check campaign rounding for {key} {field}")
    return result


def explicit(data, plans):
    """Sum the area products before dividing by process solve time."""
    rates = {}
    for key in LTS:
        runs = rates[key] = {}
        for card in ("a10", "a100"):
            row, = subset(data["mode2"], model=key, target="gpu", card=card, status="ok")
            areas = subset(data["mode2_areas"], model=key, target="gpu", card=card)
            work = (sum(int(r["cells"]) * int(r["steps"]) for r in areas) if areas
                    else int(row["cells"]) * int(row["area_steps_inc_warmup"]))
            if work != int(row["cell_steps"]) or int(row["warm_up_steps"]):
                raise ValueError(f"Check nominal steps and warm-up for {key}")
            solve, wall = float(row["solve_s"]), float(row["total_wall_s"])
            runs[card] = {
                "cells": int(row["cells"]), "solve_s": solve, "wall_s": wall,
                "nominal_mps": work / solve / 1e6, "realtime": float(row["duration_s"]) / wall,
            }
    pairs = data["mode2_pairs"]
    matches = {name: wins([r["bitwise_match"] == "True" for r in pairs if r["compared"] == target])
               for name, target in [("cpu_gpu", "a10_gpu"), ("gpu_gpu", "a100_gpu")]}
    cross = {}
    for model, case in [("cummins_151m", "cum-swe-2s-10m"), ("midg02_508k_rain", "mid-swe-2s-36m")]:
        ref, run = plans[case]["runs"]["native"], rates[model]["a100"]
        cross[model] = {"wall": ref["wall_s"] / run["wall_s"], "loop": ref["loop_s"] / run["solve_s"]}
    return {
        "scope": "Experimental, non-regulatory, hydraulically ungraded on large windows. "
                 "Official HEC-RAS 2025 timing deferred pending cloud Windows GPU credentials.",
        "nominal_mps": "Sum of total cells times accepted global steps per area / solve_s / 1e6",
        "rates": rates, "bitwise": matches, "cross_physics": cross,
    }


NAVY, TEAL, AMBER = "#1B365D", "#087F78", "#B45309"
INK, SLATE, RED = "#15283E", "#475B72", "#B42336"
LINE, TINT, WHITE = "#D6E1EB", "#F2F6FA", "#FFFFFF"
WIDTH, DPI = 1120, 200


def mesh(n):
    if n >= 1e6:
        return f"{n / 1e6:.2f}M"
    if n >= 10000:
        return f"{n / 1000:.0f}k"
    return f"{n / 1000:.1f}k" if n >= 1000 else str(n)


def realtime(x):
    return f"{x:,.0f}×" if x >= 100 else f"{x:.1f}×"


class Card:
    """Use points for layout so the screen and print versions share one geometry."""

    def __init__(self, height, title, subtitle):
        self.fig = plt.figure(figsize=(WIDTH / 72, height / 72), dpi=DPI, facecolor="none")
        self.ax = self.fig.add_axes([0, 0, 1, 1], xlim=(0, WIDTH), ylim=(height, 0))
        self.ax.set_axis_off()
        self.ax.add_patch(FancyBboxPatch((1, 1), WIDTH - 2, height - 2,
                                        boxstyle="round,pad=0,rounding_size=17",
                                        fc=WHITE, ec=LINE, lw=1.2, zorder=-10))
        self.text(28, 33, title, 19, NAVY, True)
        self.text(28, 62, subtitle, 13, SLATE)
        self.line(28, 84, WIDTH - 28, 84)

    def text(self, x, y, label, size=12, color=INK, bold=False, align="left", **kwargs):
        self.ax.text(x, y, label, fontsize=size, color=color, ha=align, va="center",
                     weight="bold" if bold else "normal", parse_math=False, **kwargs)

    def line(self, x, y, xx, yy, color=LINE, lw=1, **kw):
        self.ax.plot([x, xx], [y, yy], color=color, lw=lw, **kw)

    def rect(self, x, y, w, h, color):
        self.ax.add_patch(Rectangle((x, y), w, h, facecolor=color, edgecolor="none"))

    def point(self, x, y, color, marker="o", solid=True, size=8):
        self.ax.plot(x, y, marker, ms=size, mec=color, mew=1.6, mfc=color if solid else WHITE, zorder=4)

    def save(self, directory, name, previews):
        self.fig.canvas.draw()
        renderer = self.fig.canvas.get_renderer()
        boxes = [(t.get_text(), t.get_window_extent(renderer).padded(DPI / 72)) for t in self.ax.texts]
        problems = [label for label, box in boxes if not self.fig.bbox.contains(*box.min)
                    or not self.fig.bbox.contains(*box.max)]
        problems += [f"{a} / {b}" for (a, x), (b, y) in combinations(boxes, 2) if x.overlaps(y)]
        if problems:
            raise ValueError(f"{name} label collisions or clipping: {problems}")
        base = directory / ("v070-pareto-" + name)
        # Matplotlib breaks path commands after a space. Join those lines for
        # a compact, whitespace-clean diff without changing the coordinates.
        svg = io.StringIO()
        self.fig.savefig(svg, format="svg", metadata={"Date": None, "Creator": "RAS Commander"})
        base.with_suffix(".svg").write_text(svg.getvalue().replace(" \n", " "), encoding="utf-8", newline="\n")
        png = base.with_suffix(".png")
        self.fig.savefig(png, dpi=DPI, metadata={"Software": "RAS Commander"})
        if previews:
            shutil.copyfile(png, previews / png.name)
        plt.close(self.fig)


def ensemble_figure(campaign):
    native, a10, a100 = (campaign[p] for p in ("native", "a10", "a100"))
    batches = a10["batch_s"]
    count = a10["measured"]
    fig = Card(612, f"MIDG02 {count}-Storm Monte Carlo Pareto Frontier: Cloud Cost vs. Campaign Wall Time (v0.7.0)",
               "Mode 1   /   Only A10 completed the full campaign. Native and A100 are projections from smaller samples.")
    fig.text(28, 110, "A    Cost and occupied time", 15, NAVY, True)
    fig.text(678, 110, "B    Measured batch wall time", 15, NAVY, True)
    fig.line(647, 101, 647, 515)

    def x(hours):
        return 89 + 524 * math.log10(hours / 2) / math.log10(60)

    def y(usd):
        return 469 - 8.4 * usd

    for tick in range(0, 41, 10):
        fig.line(89, y(tick), 613, y(tick), zorder=0)
        fig.text(75, y(tick), f"${tick}", 12, SLATE, align="right")
    for tick in (2, 5, 10, 20, 50, 100):
        fig.text(x(tick), 486, str(tick), 12, SLATE, align="center")
    fig.text(32, 301, f"Cloud compute cost per {count} storms (USD)", 12, NAVY, True, "center", rotation=90)
    fig.text(350, 511, f"Campaign time for {count} storms (hours, log scale)", 12, NAVY, True, "center")

    # All three points order the same on both objectives. Connecting them as a
    # frontier would imply a tradeoff which is absent in these estimates.
    for row, label, color, tx, ty in (
        (native, "Native 7.0.2 · OCI E5.Flex, 8 cores", NAVY, 264, 157),
        (a10, "A10 · measured", TEAL, 105, 276),
        (a100, "A100 SXM4 · projected", AMBER, 318, 373),
    ):
        px, py = x(row["hours"]), y(row["cost"])
        measured = row is a10
        if row is native:
            fig.line(px - 10, py, 553, py, SLATE)
        elif measured:
            fig.line(px, py - 10, px, ty + 85, SLATE)
        else:
            fig.line(px + 10, py, 304, py, SLATE)
            fig.line(89, py, px, py, AMBER, ls="--")
            fig.line(px, py, px, y(0), AMBER, ls="--")
        fig.point(px, py, color, "o" if measured else "D", measured, 12)
        fig.text(tx, ty, label, 14, color, True)
        hours = f"{row['hours']:.1f}" if row is native else f"{row['hours']:.2f}"
        fig.text(tx, ty + 23, f"{hours} h   ·   ${row['cost']:.2f}   ·   {row['storms_per_h']:.2f} storms/h", 13,
                 bbox={"facecolor": WHITE, "edgecolor": "none", "pad": 3})
        if row is native:
            fig.text(tx, ty + 45, f"Projected from {row['measured']} storms", 12, SLATE)
        else:
            fig.text(tx, ty + 45, f"Native / GPU    {row['time_ratio']:.2f}× time    {row['cost_ratio']:.2f}× cost", 12, color)
            detail = (f"{count}/{count} storms   ·   {row['peak_gib']:.2f} GiB peak VRAM" if measured
                      else f"Based on {row['measured']} storms from the first batch")
            fig.text(tx, ty + 67, detail, 12, SLATE)

    fig.text(678, 139, f"A10   ·   {min(batches):,.0f}–{max(batches):,.0f} s per batch", 13, TEAL, True)
    for tick in range(0, 3001, 1000):
        xx = 744 + tick * 0.09
        fig.line(xx, 171, xx, 445, zorder=0)
        fig.text(xx, 462, f"{tick:,}", 11, SLATE, align="center")
    for i, seconds in enumerate(batches + a100["batch_s"]):
        repeat = i == len(batches)
        color = AMBER if repeat else TEAL
        yy = 183 + i * 24 + (12 if repeat else 0)
        fig.text(725, yy, "A100" if repeat else f"{i + 1:02}", 12, color, True, "right")
        fig.rect(744, yy - 6, seconds * 0.09, 12, color)
        fig.text(1080, yy, f"{seconds:,.0f} s", 12, INK, repeat, "right")
    fig.text(678, 491, "A100 repeated only the first A10 batch.", 12, AMBER, True)
    fig.text(678, 512, f"Each batch ran {count // len(batches)} concurrent solver sessions.", 12, SLATE)
    fig.rect(21, 535, 1078, 59, TINT)
    fig.text(35, 552, "The projected A100 point minimizes both cost and time. A10 is the only measured full-campaign point.",
             13, NAVY, True)
    fig.text(35, 577, f"Quiet cloud list rates (OCI ${native['usd_per_h']}/h, A10 ${a10['usd_per_h']}/h, "
             f"A100 ${a100['usd_per_h']}/h). Ensemble omits DSS output and varies face roughness.", 12, SLATE)
    return fig


def plan_label(key):
    if key in FOCUS:
        return "Guadalupe DW · edit" if key == EDIT else FOCUS[key]
    prefix, method, *_ = key.split("-")
    name = {"be01": "BaldEagle p01", "be06": "BaldEagle p06", "be19": "BaldEagle p19",
            "chip": "Chippewa", "cum": "Cummins", "egb": "EastGalvBay", "kz": "Kalamazoo",
            "mid": "MIDG02", "mun": "Muncie", "tuo": "Tuolumne", "upgu3": "UPGU3", "wa2": "WA2"}[prefix]
    label = f"{name} {'DW' if method == 'dw' else 'SWE'}"
    return label + (" · " + key.split("-")[-1] if prefix == "be01" else "")


def scaling_figure(plans):
    fig = Card(869, "Single-plan scaling   /   Wall time and stage agreement (v0.7.0)",
               "Eight-core OCI HEC-RAS 7.0.2 baseline   ·   Default CPU and Mode 1 GPUs   ·   Different plans, windows and mesh sizes")
    fig.text(28, 109, "A    Wall speedup by mesh size", 16, NAVY, True)
    fig.text(574, 109, "B    Where the wall time went", 16, NAVY, True)
    fig.line(554, 100, 554, 753)
    styles = {"cpu": (NAVY, "o"), "a10": (TEAL, "s"), "a100": (AMBER, "^")}
    for i, (key, (color, shape)) in enumerate(styles.items()):
        fig.point(34 + 83 * i, 137, color, shape)
        fig.text(47 + 83 * i, 137, PLATFORMS[key], 12, color, True)
    fig.text(280, 137, "Filled = pass    Open = stage miss", 12, SLATE)
    fig.text(28, 166, "Plan", 11, SLATE, True)
    fig.text(237, 166, "Cells", 11, SLATE, True, "right")

    def x(ratio):
        return 260 + 265 * math.log(ratio / 0.2) / math.log(100)

    for tick in (0.2, 0.5, 1, 2, 5, 10, 20):
        fig.line(x(tick), 180, x(tick), 731, SLATE if tick == 1 else LINE)
        fig.text(x(tick), 166, f"{tick}×", 11, NAVY, tick == 1, "center")
    for i, key in enumerate(sorted(plans, key=lambda k: plans[k]["cells"])):
        plan = plans[key]
        y = 191 + i * 23
        if key in FOCUS:
            fig.rect(23, y - 11, 513, 22, TINT)
        fig.text(28, y, plan_label(key), 11, NAVY, key in FOCUS)
        fig.text(237, y, mesh(plan["cells"]), 11, SLATE, align="right")
        # Offset the hardware lanes vertically, retaining the exact x coordinate
        # even when two devices have nearly equal speed.
        for j, (platform, (color, shape)) in enumerate(styles.items()):
            if platform in plan["runs"]:
                run = plan["runs"][platform]
                fig.point(x(run["speedup"]), y + (j - 1) * 6.9, color, shape, run["stage_pass"], 5.4)
    fig.text(28, 749, "Native wall / engine wall  ·  log scale  ·  higher is faster", 12, SLATE)

    for xx, color, label in [(574, NAVY, "Init / ramp-up"), (739, TEAL, "Stepping loop"), (910, "#B7C6D8", "Other wall time")]:
        fig.rect(xx, 132, 13, 11, color)
        fig.text(xx + 20, 137, label, 12, SLATE)
    fig.text(574, 166, "Bars scaled to each native run", 11, SLATE)
    for xx, label in [(926, "Setup (s)"), (1002, "Loop (s)"), (1086, "Wall (s)")]:
        fig.text(xx, 166, label, 11, SLATE, True, "right")
    for i, (key, name) in enumerate(FOCUS.items()):
        y = 190 + i * 95
        rows = plans[key]["runs"]
        fig.rect(569, y - 10, 524, 20, TINT)
        fig.text(574, y, f"{name}   /   {mesh(plans[key]['cells'])} cells", 11.5, NAVY, True)
        scale = 206 / rows["native"]["wall_s"]
        for j, (platform, label) in enumerate(PLATFORMS.items()):
            yy = y + 20 + 17 * j
            row = rows[platform]
            fig.text(574, yy, label, 11, SLATE)
            fig.rect(629, yy - 5, row["wall_s"] * scale, 10, "#B7C6D8")
            fig.rect(629, yy - 5, row["setup_s"] * scale, 10, NAVY)
            fig.rect(629 + row["setup_s"] * scale, yy - 5, row["loop_s"] * scale, 10, TEAL)
            for xx, field in [(926, "setup_s"), (1002, "loop_s"), (1086, "wall_s")]:
                fig.text(xx, yy, seconds(row[field]), 11, INK, field == "wall_s", "right")
    original, edit = (plans[k]["runs"]["a10"] for k in (GUAD, EDIT))
    fig.rect(21, 771, 1078, 80, TINT)
    fig.text(34, 790, f"Guadalupe on A10    /    Original    {original['speedup']:.2f}× wall   ·   "
             f"bitwise stage match ({original['max_stage_ft']:.1f} ft)   ·   Check outlet flow even when stages match.", 12, NAVY, True)
    fig.text(34, 813, f"152 outlets open    /    {edit['speedup']:.2f}× wall is diagnostic only. "
             f"Both GPUs missed stage by {edit['max_stage_ft']:.3f} ft. CPU stages matched bit for bit.", 12, RED, True)
    fig.text(34, 836, "A stage pass covers cell water levels only. Missing symbols indicate no run. Other time includes file I/O and teardown.", 12, SLATE)
    return fig


def seconds(value):
    """Round published seconds at decimal ties, including the Kalamazoo loop."""
    return str(Decimal(str(round(value, 10))).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def explicit_figure(summary):
    rates, matches = summary["rates"], summary["bitwise"]
    fig = Card(689, "Mode 2b   /   Explicit GPU local time stepping (v0.7.0)",
               "Experimental · Ungraded · Different physics     /     Non-regulatory   ·   Large windows have no hydraulic grade")
    fig.text(28, 111, "A    Nominal cell-steps/s (millions)", 15, NAVY, True)
    fig.text(625, 111, "B    A100 throughput (× real time)", 15, NAVY, True)
    fig.line(606, 100, 606, 488)
    fig.text(28, 139, "Plan and mesh size", 12, SLATE)
    fig.text(516, 139, "A10", 12, NAVY, True, "right")
    fig.text(585, 139, "A100", 12, TEAL, True, "right")
    fig.text(625, 139, "Simulated time / total wall time   ·   log scale", 12, SLATE)
    for tick in (0, 250, 500):
        xx = 220 + 0.46 * tick
        fig.line(xx, 157, xx, 460, zorder=0)
        fig.text(xx, 477, str(tick), 11, SLATE, align="center")

    def x(speed):
        return 810 + math.log10(speed / 10) * 97

    for tick in (10, 100, 1000):
        fig.line(x(tick), 157, x(tick), 460)
        fig.text(x(tick), 477, f"{tick:,}×", 11, SLATE, align="center")
    for i, (model, label) in enumerate(LTS.items()):
        y = 179 + i * 43
        fig.text(28, y - 7, label, 12, INK, True)
        fig.text(28, y + 10, mesh(rates[model]["a10"]["cells"]) + " cells", 11, SLATE)
        for card, offset, xx, color in [("a10", -6, 516, NAVY), ("a100", 6, 585, TEAL)]:
            rate = rates[model][card]["nominal_mps"]
            fig.rect(220, y + offset - 4.5, 0.46 * rate, 9, color)
            fig.text(xx, y, f"{rate:.1f}", 12, color, True, "right")
    order = sorted(rates, key=lambda k: rates[k]["a100"]["realtime"], reverse=True)
    for i, key in enumerate(order):
        y = 179 + i * 43
        speed = rates[key]["a100"]["realtime"]
        fig.text(625, y, LTS[key], 12, INK, True)
        fig.line(810, y, x(speed), y, "#99CEC8", 4)
        fig.point(x(speed), y, TEAL, size=8)
        fig.text(1088, y, realtime(speed), 13, TEAL, True, "right")
    fig.rect(21, 500, 1078, 89, TINT)
    fig.text(34, 519, "Rain on grid   /   Zero warm-up, different losses", 13, NAVY, True)
    fig.text(34, 545, "HEC-RAS 7.0.2 / A100    ·    overall wall and native loop / explicit solve", 12, SLATE)
    for x0, (key, ratios) in zip((34, 328), summary["cross_physics"].items()):
        fig.text(x0, 571, f"{LTS[key].split(' ·')[0]}    {ratios['wall']:.3g}× wall   /   {ratios['loop']:.3g}× loop", 12, NAVY, True)
    fig.text(663, 519, "Bitwise numerical payload matches", 13, NAVY, True)
    fig.text(663, 545, f"CPU–GPU   {matches['cpu_gpu']}      ·      A10–A100   {matches['gpu_gpu']}", 13, TEAL, True)
    fig.text(663, 571, "Controls included. Hydraulic accuracy is ungraded.", 12, SLATE)
    fig.text(28, 611, "Nominal rate = sum of (total mesh cells × accepted global steps) per area / solve seconds. Local substeps and retries are excluded.", 11.5, SLATE)
    fig.text(28, 636, "Guadalupe uses independent areas. MIDG02 flow has no rain. Dry starts and differing forcing limit comparisons across plans.", 11.5, SLATE)
    fig.text(28, 661, "Head-to-head timing against official HEC-RAS 2025 is deferred pending cloud Windows GPU credentials.", 12, NAVY, True)
    return fig


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("data", type=Path)
    parser.add_argument("--out", type=Path, default=ASSETS)
    parser.add_argument("--previews", type=Path)
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    if args.previews:
        args.previews.mkdir(parents=True, exist_ok=True)
    mpl.rcdefaults()
    mpl.rcParams.update({"font.family": "DejaVu Sans", "svg.fonttype": "path", "svg.hashsalt": SOURCE})
    data = read_data(args.data)
    plans, counts = single_plans(data)
    costs = campaign(data)
    mode2 = explicit(data, plans)
    for name, draw, values in [("ensemble-cost-throughput", ensemble_figure, costs),
                               ("single-plan-scaling", scaling_figure, plans),
                               ("explicit-lts-ladder", explicit_figure, mode2)]:
        draw(values).save(args.out, name, args.previews)
    meta = {
        "source": SOURCE, "cpu_faster": counts, "eight_core": plans,
        "campaign": costs, "explicit": mode2,
    }
    (args.out / "v070-pareto.json").write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8", newline="\n")


if __name__ == "__main__":
    main()
