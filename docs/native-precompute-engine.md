---
title: Experimental Rust Plan Pre-Compute Engine (fast-precompute)
description: Opt-in experimental Rust reproduction of HEC-RAS Stage 2 ("Completing Geometry, Flow and Plan") for qualified fingerprinted unsteady plans. Not for regulatory use.
social_image: assets/ras-commander-fast-precompute_social.png
social_image_alt: "RAS Commander Fast-Precompute: Experimental Rust Plan Pre-Compute Engine (Opt-In)"
---
<a id="precompute-engine"></a>

# Plan Pre-Compute Engine (fast-precompute, experimental)

<p align="center"><img src="../assets/ras-commander-fast-precompute_logo.svg" alt="RAS Commander Fast-Precompute: Experimental Rust Plan Pre-Compute Engine (Opt-In)" width="450"></p>

!!! warning "Experimental · Opt-In Only · Not for Regulatory Use"
    `ras-commander-fast-precompute` (`fast-precompute`) is an **experimental, opt-in** open-source
    (MIT) Rust reproduction of HEC-RAS Stage 2 ("Completing Geometry, Flow and Plan"). It is not
    HEC-RAS, is independent of HEC/USACE, and is **not for regulatory use**. Native HEC-RAS remains
    the default plan pre-compute engine in RAS Commander. Unqualified plans or unverified inputs
    are refused fail-closed before anything is written. Always compare outputs and downstream
    solves against native HEC-RAS before relying on them for research or non-regulatory work.

`fast-precompute` (**0.1.0**) replaces **Stage 2** of the unsteady plan pipeline: given a qualified
project, plan, flow, and geometry cache (`.gNN.hdf`), it writes the same pre-solve handoff bundle
that HEC-RAS hands to `RasUnsteady`: the temporary plan HDF (`.pNN.tmp.hdf`), the `.bNN` boundary
sidecar, and the `.xGG` execution sidecar. It sits directly between
[`fast-preprocess`](native-preprocess-engine.md) (Stage 1) and [`fast-unsteady`](native-unsteady-engine.md) (Stage 3).

## Qualified scope and fail-closed guard (0.1.0) {#precompute-scope}

`fast-precompute` admits a plan **only** when its project, plan number, and every fingerprinted
input revision match a qualified profile and qualified geometry cache. Any other project, modified
input, steady (`.fNN`) or quasi-unsteady (`.qNN`) plan, or missing DSS feature is **refused with
exit code 3 before anything is written**:

```text
fast-precompute capabilities Project.p01           # exit 3 and a named reason if refused
fast-precompute build Project.p01 --out NEW_DIR    # writes .pNN.tmp.hdf, .bNN, and .xGG atomically
```

Published **0.1.0** qualification record (receipt SHA-256 hashes in
[docs/equivalence.md](https://github.com/gpt-cmdr/ras-commander-fast-precompute/blob/main/docs/equivalence.md)):

| Scope | HEC-RAS | Result |
|---|---|---|
| Official HEC-RAS example archive (92 registered unsteady plans: 1D, 2D, coupled, pipes, sediment, rules, breaches, DSS6) | 7.0.2 (8-core archived references) | **90 of 92 pass** (88 bitwise, 2 equivalent under a scoped allowlist; `BaldEagleCrkMulti2D` p03 and p06 refused on stock `g09` with `input.fingerprint`) |
| `BaldEagleCrkMulti2D` stock plans `p01–p06`, `p13`, `p15`, `p17–p19` | 7.0.2 (1 core) | **11 of 11 equivalent on Windows** (`p06` bitwise on Windows; on Linux, `p06` differs at rounding level `<= 1.16e-10` in 3 precipitation-weight entries) |
| Klawitter `p01` (DSS7, pipes) & USGS Toro Negro Lower `p08` (1D restart) | 7.0.2 | **Bitwise** (152 datasets / 80 datasets + byte-identical sidecars) |
| USGS Siletz River `p08` & FEMA eBFE Amite `WA2 p01` | 7.0.1 | **Bitwise** (regression cases; not requalified at 7.0.2) |
| FEMA eBFE Amite `WA3 p01` (same-area 2D DW, same-mesh weirs, DSS6) | 7.0.2 (1 core) | **Equivalent** under default allowlist (130 datasets; `.b01`/`.x01` byte-identical; single witness with `--cores 1 --frozen-geometry-ledger`) |

`fast-precompute` reads native HEC-RAS 7.0.2 geometry HDFs by default; geometry HDFs written by
`fast-preprocess 0.2.0` are accepted only for the seven plans recorded in
[docs/equivalence.md](https://github.com/gpt-cmdr/ras-commander-fast-precompute/blob/main/docs/equivalence.md#geometry-written-by-fast-preprocess-020).

## Installation {#precompute-installation}

`ras-commander-fast-precompute` **0.1.0** (experimental, MIT license) is distributed via
[GitHub Releases](https://github.com/gpt-cmdr/ras-commander-fast-precompute/releases) and source at
[gpt-cmdr/ras-commander-fast-precompute](https://github.com/gpt-cmdr/ras-commander-fast-precompute)
for Windows `x86_64` and Linux `x86_64` (glibc 2.28+), with full CLI usage, equivalence, and
92-plan records in the [Fast-Precompute Developer Docs](https://rascommander.info/fastprecompute/).
It is not published to PyPI or crates.io and is not installed automatically with RAS Commander.
