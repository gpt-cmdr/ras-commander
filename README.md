# RAS Commander (ras-commander)

<p align="center">
  <img src="ras-commander_logo.svg" width=70%>
</p>

<p align="center">
  <strong>An open-source project of <a href="https://clbengineering.com/">CLB Engineering Corporation</a></strong><br>
  <em>LLM-Forward Engineering Solutions</em><br>
  <a href="https://rascommander.info/ras/">RAS Commander Documentation</a>
</p>

---

RAS Commander is a Python library for automating HEC-RAS operations, providing a set of tools to interact with HEC-RAS project files, execute simulations, and manage project data. CLB Engineering has developed it in public since 2024 using the LLM Forward approach, in which licensed professional engineers work with Large Language Models while remaining in responsible charge of the results.

This library was initially conceptualized in the Australian Water School course "AI Tools for Modelling Innovation", and subsequently expanded to cover much of the basic functionality of the HECRASController COM32 interface using open-source python libraries and extend python tooling to the 6.x series of HEC-RAS. This library uses a Test Driven Development strategy, leveraging the publicly-available HEC-RAS Example projects to create repeatable demonstration examples. The "Commander" moniker is inspired by the "Command Line is All You Need" approach to HEC-RAS automation that was first implemented in the HEC-Commander Tools repository.

**March 2026 Update:** RAS Commander now supports a fully agentic engineering experience using CLI coding agents and agent SDK's to extend library functions and assist H&H engineers with common modeling tasks such as importing external data, performing QAQC reviews, validating project file paths, AEP and historic storm modeling, or any of the other functionality supported by, or imminently extendable from existing functions, in composable long form agentic workflows. Agents are instructed to work with humans in the loop: demonstrating their steps, maintaining modeling logs, and creating reproducible deliverables that can be externally verified directly in the HEC-RAS GUI. Long term memory is arranged in a hierarchical knowledge structure with progressive disclosure. Agents, skills, rules and cognitive memory systems are included to assist the user with solidifying LLM-written code into deterministic workflows in a continual learning loop, along with a file-based memory system to assist with long term task planning and execution across many conversations and subagents.

## Native Rust HDF engine

ras-commander reads HEC-RAS HDF files (plan results, geometry, terrain and
land-cover sidecars) through its native HDF engine, written in Rust and
published as
[`ras-commander-fast-hdf`](https://github.com/gpt-cmdr/ras-commander-fast-hdf)
(MIT). `pip install ras-commander` installs it automatically on Windows x64,
Linux x64 and macOS arm64; no extra and no code changes are needed.

- **Identical results.** Public `Hdf*` methods return the same values, dtypes,
  columns, index, CRS, attributes and exceptions as the h5py reference
  implementation. On Windows and Linux this was checked on 201 public method
  cases across 137 HEC-RAS 5.x–7.x files (3,800 method × file pairs).
- **Faster on large models.** Against ras-commander 0.106.1 (before the
  engine), ras-commander 0.112.0 with ras-commander-fast-hdf 0.2.5 is 41.8×
  faster at building 2D cell polygons on a 582,931-cell mesh, 10–16× faster at
  per-cell and per-face summaries, 7–8× faster at mesh time series on the
  largest test models, and 690× faster at the fluvial-pluvial boundary on an
  18,066-cell mesh; small calls stay within a few milliseconds. The method,
  software versions, commits, machine and full tables are in the
  [release benchmark](https://rascommander.info/ras/native-hdf-engine/#release-benchmark-public-methods)
  (source: [`docs/native-engine.md`](docs/native-hdf-engine.md#release-benchmark-public-methods))
  and on the [Performance](https://rascommander.info/fasthdf/performance/) page.
  This makes it practical to extract results from many large 2D models for
  flood science, research and new kinds of analysis.
- **h5py fallback.** In the default `auto` mode, any read the engine refuses,
  and any method not yet proven on the test corpus, uses h5py. Set
  `RAS_COMMANDER_FAST_HDF=h5py` to turn the engine off. On platforms without
  a wheel, the engine is not installed and every read uses h5py.

See [Native Rust HDF engine](https://rascommander.info/ras/native-engine/) for
modes, qualification evidence, performance and limitations.

## Native Rust mapping engine

`RasFim` uses the separate
[`ras-commander-fast-map`](https://github.com/gpt-cmdr/ras-commander-fast-map)
engine for horizontal and sloping Depth/WSE mapping of computed physical 2D
cells. Install `ras-commander[fim]` for its Windows/Linux x64 wheel and Python
preparation/delivery stack. The compatible command remains `ras2fim-batch`.
Rust consumers can use the crate or `cargo install ras-commander-fast-map --locked`.

Mapping supports bbox/polygon masks, shared terrain, bounded timestep concurrency,
and optional cell-face/depth-weighted sloping. Models with 1D river/cross-section
geometry are rejected. The Rust mapping engine does not require Python, GDAL
or HEC-RAS; the Commander workflow uses Python for HDF preparation and GeoTIFF
delivery. Preparing missing stored corner elevations remains an explicit
Windows/HEC-RAS/pythonnet operation.

See the [Mapping Engine guide](https://rascommander.info/ras/native-mapping-engine/)
for installation, per-model comparisons, exact-match scopes and terrain-layout
requirements. The engine's numerical modules are unchanged by this packaging
extraction; existing timing observations are not new distribution benchmarks.

## Mesh engine (fast-mesh, opt-in)

HEC-RAS stays the default 2D mesh engine. `GeomMeshEngine.build_mesh(engine="fast-mesh")`
opts in to the released `ras-commander-fast-mesh` engine, which reproduces the
HEC-RAS 7.0.1 or RAS2025 mesher rules. It is independent of HEC and is not official
HEC software. `engine="auto"` uses it only for a project that has been qualified and
approved:

```python
from ras_commander import RasEngineQualification

report = RasEngineQualification.validate_mesh(r"D:\models\Muncie", "02")  # 15 mesh tables vs HEC-RAS 7.0.1
if report.equivalent:
    report.approve()
```

Run the validation on your own project before relying on the engine. If it finds a
gap, file an issue or PR with the gap report it writes; the report holds no project
data by default. Install it with `pip install "ras-commander[fast-mesh]"` (published on
[PyPI](https://pypi.org/project/ras-commander-fast-mesh/) and
[crates.io](https://crates.io/crates/ras-commander-fast-mesh), source at
[gpt-cmdr/ras-commander-fast-mesh](https://github.com/gpt-cmdr/ras-commander-fast-mesh)). See
[Mesh engine (fast-mesh)](https://rascommander.info/ras/native-mesh-engine/).

## Experimental Rust compute engines (opt-in only)

> **Experimental · Opt-In Only · Not for Regulatory Use.** Native HEC-RAS remains the
> default for every compute stage. These three independent open-source Rust engines are
> strictly **opt-in**, refuse unsupported features fail-closed, and are **not for
> regulatory use** (FEMA studies, permitting, or certification must use official HEC-RAS).

| Stage | Engine | Purpose & Docs |
|---|---|---|
| Stage 1 · Geometry preprocessing | [**`fast-preprocess`**](https://github.com/gpt-cmdr/ras-commander-fast-preprocess) (`0.2.0`) | Computes 2D/SA+2D/1D/pipe geometry property tables and standalone `build-hdf`. Opt-in via `GeomPreprocessor` / `RasCmdr.compute_plan(preprocess_engine="rust")`; qualify with `GeomPreprocessor.validate_rust_equivalence()`. [Engine docs](https://rascommander.info/fastpreprocess/) · [User guide](https://rascommander.info/ras/native-preprocess-engine/) |
| Stage 2 · Plan pre-compute | [**`fast-precompute`**](https://github.com/gpt-cmdr/ras-commander-fast-precompute) (`0.1.0`) | Reproduces HEC-RAS "Completing Geometry, Flow and Plan" (`.pNN.tmp.hdf`, `.bNN`, `.xGG`) for qualified fingerprinted plans; refuses unqualified/modified inputs before writing anything. [Engine docs](https://rascommander.info/fastprecompute/) · [Overview](https://rascommander.info/ras/native-precompute-engine/) |
| Stage 3 · Unsteady solve | [**`fast-unsteady`**](https://github.com/gpt-cmdr/ras-commander-fast-unsteady) (`0.7.0`) | Solves qualified 1D (FD/FV), 2D (DW, SWE-ELM, SWE-LIA), and coupled 1D/2D unsteady plans from a pre-solve bundle. Opt-in via `RasCmdr.compute_plan(engine="rust")`. [Engine docs](https://rascommander.info/fastunsteady/) · [Overview](https://rascommander.info/ras/native-unsteady-engine/) |

**Compare native vs. `fast-unsteady` before relying on outputs:** RAS Commander wraps
`fast-unsteady`'s comparison harness (`harness/compare.py`) in `RasValidate.compare_engines()`,
running official HEC-RAS and `fast-unsteady` side by side on separate project copies and grading
the result **L1** (bitwise exact), **L2** (within 0.01 ft or 0.003 m WSE plus flow/volume checks), **L3**
(statistical noise floor), or **other** (`not_at_parity` / `refused`) with a retained Markdown
and JSON report so engineers can decide whether outputs are fit for their **research and
non-regulatory** work:

```python
from pathlib import Path
from ras_commander import RasValidate, init_ras_project

project = init_ras_project(Path("models/JunctionHydraulics"), "7.0.2")
comparison = RasValidate.compare_engines(
    "04",
    ras_object=project,
    rust_executable=Path("tools/fast-unsteady.exe"),
    compare_script=Path("tools/fast-unsteady/harness/compare.py"),
    output_folder=Path("runs/junction-parity"),
    rust_accept_omitted_outputs=["dss_output"],
    num_cores=1,
)
print(comparison.status, comparison.parity_level, comparison.report_path)
```

See [Native Rust Engines](https://rascommander.info/ras/native-engine/),
[Native Engine Compatibility](https://rascommander.info/ras/engine-compatibility/), and
[Compare a plan with the Rust unsteady engine](https://rascommander.info/ras/user-guide/plan-execution/#compare-a-plan-with-the-rust-unsteady-engine).

## Docker, Slurm, and Apptainer

Use `RasDocker` for Wine preprocessing and native Linux unsteady computation
on Windows or Linux, `RasApptainer` for one prepared native unsteady plan per
Slurm allocation, or `RasSlurm` for portable execution request pools.

- [Choose an execution backend](https://rascommander.info/ras/user-guide/execution-backends/)
- [Docker setup and two-stage workflow](https://rascommander.info/ras/user-guide/container-execution/)
- [Docker Hub images, digests, and qualification](https://rascommander.info/ras/user-guide/container-images/)
- [Slurm + Apptainer tutorial](https://rascommander.info/ras/user-guide/slurm-apptainer-execution/)
- [Portable Slurm execution](https://rascommander.info/ras/user-guide/slurm-portable-execution/)

Published matching Wine/native image pairs cover HEC-RAS 6.5, 6.6, and 7.0.1
on linux/amd64. Docker qualification and live qualification of a specific
Slurm/SIF workflow are separate; see each guide's limits.

## LLM Forward Engineering

<a href="https://clbengineering.com/">
  <img src="docs/assets/CLBEngineeringHzLogo.png" alt="CLB Engineering Corporation" width="280" align="right" style="margin-left: 16px; margin-bottom: 8px;">
</a>

This library was developed using the **[LLM Forward](https://clbengineering.com/llm-forward)** approach -- a framework pioneered by [CLB Engineering Corporation](https://clbengineering.com/) for responsible adoption of Large Language Models in professional engineering practice. LLM Forward places professional responsibility first while positioning LLMs forward to accelerate insight and automation.

**Core Tenets:**
- **Professional Responsibility First** -- Public safety, ethics, and licensure remain paramount
- **LLMs Forward (Not First)** -- Technology accelerates engineering insight without replacing professional judgment
- **Multi-Level Verifiability** -- HEC-RAS GUI review + visual outputs + code audit trails
- **Human-in-the-Loop** -- Licensed professionals in responsible charge at all times

See [LLM Forward Development](https://rascommander.info/ras/development/llm-development/) for full philosophy and best practices.

[![Documentation](https://img.shields.io/badge/docs-rascommander.info-1a365d)](https://rascommander.info/ras/)

**[📖 Full Documentation](https://rascommander.info/ras/)** | *[ASFPM Presentation](https://drive.google.com/file/d/1kX0twae8NrpLwR0iQ0Dmd8zAXdq-pYXD/view)* | **[CLB Engineering](https://clbengineering.com/)**

## Repository Author

**[William Katzenmeyer, P.E., C.F.M.](https://clbengineering.com/llm-forward)**
Owner & Vice President, [CLB Engineering Corporation](https://clbengineering.com/)

This library demonstrates the **LLM Forward** approach to engineering software development -- a framework emphasizing professional responsibility first while leveraging large language models to accelerate insight and automation.


## Don't Ask Me, Ask a GPT!

This repository has several methods of interaction with Large Language Models and LLM-Assisted Coding built right in:

1. **[Claude Code Agentic Infrastructure](https://github.com/gpt-cmdr/ras-commander/tree/main/.claude)**: A comprehensive cognitive infrastructure built for [Anthropic's Claude Code](https://docs.anthropic.com/en/docs/claude-code) CLI tool. The `.claude/` directory contains specialized **agents**, **skills**, **rules**, and **commands**. Claude loads `CLAUDE.md`, which imports the shared `AGENTS.md` contract so Claude and Codex stay aligned.

2. **Codex Support**: Codex reads the canonical `AGENTS.md` hierarchy directly. Shared skills can be exposed through the generated `.agents/skills/` bridge without copying skill content. Claude Code and Codex are the production harnesses for this repository; other tools may still read the markdown context but are not the standard setup.

3. **[Full Documentation](https://rascommander.info/ras/)**: Comprehensive API documentation, user guides, and example notebooks. Includes installation guide, quick start, and detailed class references.

4. **[RAS Commander Library Assistant on ChatGPT](https://chatgpt.com/g/g-TZRPR3oAO-ras-commander-library-assistant)** _(Deprecated - CLI agents preferred)_: This GPT is no longer actively maintained. For the best experience, use Claude Code or other CLI agents with the repository's built-in cognitive infrastructure.


## Background

The ras-commander library emerged from the initial test-bed of LLM Forward engineering represented by the [HEC-Commander tools](https://github.com/gpt-cmdr/HEC-Commander) Python notebooks. These notebooks served as a proof of concept, demonstrating the value proposition of automating HEC-RAS operations through responsible LLM adoption.

In 2024, William Katzenmeyer taught a series of progressively more complex webinars demonstrating how to use simple prompting, example projects, and natural language instruction to effectively code HEC-RAS automation workflows, culminating in a 6-hour course. The library published for utilization in that course, [awsrastools](https://github.com/gpt-cmdr/awsrastools), served as a foundation of examples which were iteratively extended into the full RAS-Commander library using LLM Forward development principles.

Unlike the original notebook by the same name, this library is not focused on parallel execution across multiple machines. Instead, it is focused on providing a general-purpose python API for interacting with HEC-RAS projects, and building an AI-friendly library that will allow new users to quickly scaffold their own workflows into a python script. Example notebooks are provided, but the intention is to empower engineers, software developers, GIS personnel and data analysts to more easily access and interact with HEC-RAS data in a python environment. Also, by publishing these examples publicly, with complete working code examples and LLM optimization, future users can readily rewrite the key functions of the library for inclusion into their own preferred libraries, languages or return formats.

## Features

If you've ever read the book "Breaking the HEC-RAS Code" by Chris Goodell, this library is intended to be an AI-coded, pythonic library that provides a modern alternative to the HECRASController API.  By leveraginging modern python features libraries such as pandas, geopandas and H5Py (favoring HDF data sources wherever practicable) this library builds functionality around HEC-RAS 6.2+ while maintaining as much forward compatibilty as possible with HEC-RAS 2025.  

HEC-RAS Project Management & Execution
- Multi-project handling with parallel and sequential execution
- Command-line execution integration
- **Smart execution skip** (NEW in v0.88.0) - automatic staleness detection, skips re-runs when results are current
- Project folder management and organization
- Multi-core processing optimization
- Progress tracking and logging
- Execution error handling and recovery

Legacy Version Support (NEW in v0.81.0)
- **RasControl class** for HEC-RAS 3.x-4.x via COM interface (HECRASController)
- ras-commander style API - use plan numbers, not file paths
- Extract steady state profiles AND unsteady time series
- Run plans with automatic current plan setting
- Supports versions: 3.1, 4.1, 5.0.x (501-507), 6.0, 6.3, 6.6
- Version migration validation and comparison
- Open-operate-close pattern prevents conflicts with modern workflows
- Seamless integration with ras-commander project management
- See `examples/17_legacy_1d_automation_with_hecrascontroller_and_rascontrol.ipynb` for complete usage

HDF Data Access & Analysis
- 2D mesh results processing (depths, velocities, WSE)
- Cross-section data extraction
- Boundary condition analysis
- Structure data (bridges, culverts, gates)
- Pipe network and pump station analysis
- Fluvial-pluvial boundary calculations
- Infiltration and precipitation data handling
- Infiltration and soil data handling
- Land cover and terrain data integration
- Weighted parameter calculations for hydrologic modeling

Headless 2D Mesh Generation (NEW — `GeomMesh`)
- **Programmatic mesh generation** without the HEC-RAS GUI — calls RasMapperLib .NET methods via pythonnet
- Cell size control, breakline spacing (near/far), and automatic mesh quality fixing
- Text-first architecture: edits `.g##` text, compiles HDF as needed, never accepts HDF as input
- Multi-tier auto-fix loop: short-segment removal, aspect-ratio escalation, midpoint insertion, perimeter simplification, Douglas-Peucker
- Breakline-aware seed generation via .NET `RegenerateMeshPoints` (reflection on private method)
- Mesh sensitivity analysis workflow — see `examples/230_mesh_sensitivity_analysis.ipynb`
- Requires: HEC-RAS 6.6 installed (for RasMapperLib DLLs), `pip install pythonnet`

RASMapper Data Integration
- RASMapper configuration parsing (.rasmap files)
- Terrain, soil, and land cover HDF paths
- Profile line paths
- Calculated layers: programmatic WSE comparison (Existing vs. Proposed) with .rasscript generation
- Viewport-dynamic symbology for calculated layer raster output

Model Discovery & Download (NEW - Experimental)
- Unified catalog for discovering HEC-RAS models from 25+ documented public sources
- Federal sources: USGS ScienceBase (implemented), FEMA BLE (planned)
- State sources: Virginia VFRIS, Wisconsin DNR, North Carolina FRIS (planned)
- County sources: Henrico VA, Harris County TX M3 (planned)
- Note: USACE official examples already available via `RasExamples` class
- Advanced filtering: location, type, tags, spatial extent, file size, dates
- Automatic download and extraction with validation
- See `examples/600_discovering_hecras_models_from_usgs.ipynb` for usage
- Requires: `pip install sciencebasepy` for USGS access

Manning's n Coefficient Management
- Base Manning's n table extraction and modification
- Regional overrides for spatially-varied roughness
- Direct editing of geometry file Manning values

Infiltration & Soil Analysis
- Soil statistics calculation and analysis
- Infiltration parameter management and scaling
- Weighted average parameter calculation
- Raster-based soil data processing

RAS ASCII File Operations
- Plan file creation and modification
- Geometry file parsing examples 
- Unsteady flow file management
- Project file updates and validation  

Note about support for Pipe Networks:  As a relatively new feature, only read access to Pipe Network geometry and results data has been included.  Users will need to code their own methods to modify/add pipe network data, and pull requests are always welcome to incorporate this capability.

Note about version support: The modern HDF-based features target HEC-RAS 6.2+ for optimal compatibility. HEC-RAS 5.0.x plan execution is supported through the version-aware `RasCmdr.compute_plan()` command path. For HEC-RAS 3.1/4.1 and legacy steady-profile extraction, use the COM-based `RasControl` class (see [notebook 121](examples/121_legacy_hecrascontroller_and_rascontrol.ipynb)).

## Installation

#### Quick Install (all optional dependencies)

```bash
pip install ras-commander[all]
```

#### Standard Install

```bash
pip install --upgrade ras-commander
```

The standard install provides project inventory and direct HDF access, with
the native Rust HDF engine on Windows x64, Linux x64 and macOS arm64.
Downloading example projects with `RasExamples` and running the example
notebooks need the `full` extra (`pip install "ras-commander[full]"`). For a
lean batch runner that also executes plans through `RasCmdr.compute_plan()`, use:

```bash
pip install --upgrade "ras-commander[compute]"
```

The `compute` surface excludes RasControl/COM and the geospatial and plotting
stacks. HDF result functions that return xarray objects or GeoDataFrames need
the `full` extra; use `pip install "ras-commander[compute,full]"` to run plans
and extract those results in one environment. It does not bypass ras-commander: `RasCmdr` still constructs and owns
the HEC-RAS command-line execution, message handling, verification options, and
normal post-compute DataFrame refreshes.

If you have dependency issues with pip (especially if you have errors with numpy), try clearing your local pip packages `C:\Users\your_username\AppData\Roaming\Python\` and then creating a new virtual environment.

### Extras

Install only what you need using pip extras:

| Extra | What it adds | Install command |
|-------|-------------|-----------------|
| `compute` | Lean command-line plan execution and process supervision (no RasControl/COM) | `pip install ras-commander[compute]` |
| `execution` | Alias for `compute` | `pip install ras-commander[execution]` |
| `full` | Historical ras-commander feature dependency set | `pip install ras-commander[full]` |
| `all` | Full feature set plus every optional integration below | `pip install ras-commander[all]` |
| `remote-all` | All remote worker dependencies (Docker, plus paramiko for SSH-hosted Docker staging) | `pip install ras-commander[remote-all]` |
| `gui` | GUI automation & screenshots (Pillow) | `pip install ras-commander[gui]` |
| `usgs` | USGS gauge data (dataretrieval) | `pip install ras-commander[usgs]` |
| `notebooks` | Example notebook deps (rasterio, pyproj, aiohttp, dataretrieval) | `pip install ras-commander[notebooks]` |
| `dss` | Java backend for DSS (pyjnius; requires Java JRE/JDK 8+). The default native DSS engine, `ras-commander-fast-dss`, is a core dependency on Windows x64, Linux and macOS | `pip install ras-commander[dss]` |
| `fast-mesh` | Released, opt-in Rust 2D mesh engine (`ras-commander-fast-mesh>=0.1.1,<0.2`, Windows x64 and Linux x86_64 wheels; HEC-RAS remains default) | `pip install "ras-commander[fast-mesh]"` |
| `precip-huc12` | HUC12 watershed boundaries (pygeohydro) | `pip install ras-commander[precip-huc12]` |

Combine extras as needed: `pip install ras-commander[notebooks,usgs,dss]`

### Core Dependencies (installed automatically)

h5py, numpy, pandas, and, on Windows x64, Linux x64 and macOS arm64, the
native HDF engine `ras-commander-fast-hdf`. The former `fast` and `fast-hdf`
extras are no longer needed; they remain so existing install commands keep
working. The `compute` extra adds psutil and pywin32 on
Windows for process and dialog supervision. Install `full` or `all` for the
geospatial, plotting, scientific, precipitation, and remote-data feature stack.

Note: `pathlib` is built into Python 3.4+ and does not need to be installed separately.


#### Work in a Local Copy

If you want to make revisions and work actively in your local version of ras-commander, just skip the pip install rascommander step above and clone a fork of the repo to your local machine using Git (ask ChatGPT if you need help).  Most of the notebooks and examples in this repo have a code segment similar to the one below, that works as long as the script is located in a first-level subfolder of the ras-commander repository:
```
# Flexible imports to allow for development without installation
try:
    # Try to import from the installed package
    from ras_commander import init_ras_project, RasExamples, RasCmdr, RasPlan, RasGeo, RasUnsteady, RasUtils, ras
except ImportError:
    # If the import fails, add the parent directory to the Python path
    current_file = Path(__file__).resolve()
    parent_directory = current_file.parent.parent
    sys.path.append(str(parent_directory))
    # Alternately, you can just define a path sys.path.append(r"c:/path/to/rascommander/rascommander)")
    
    # Now try to import again
    from ras_commander import init_ras_project, RasExamples, RasCmdr, RasPlan, RasGeo, RasUnsteady, RasUtils, ras
```
It is highly suggested to fork this repository before going this route, and using Git to manage your changes!  This allows any revisions to the ras-commander classes and functions to be actively edited and developed by end users. The folders "/workspace/, "/projects/", or "my_projects/" are included in the .gitignore, so users can place you custom scripts there for any project data they don't want to be tracked by git.

## Quick Start Guide

```
from ras_commander import init_ras_project, RasCmdr, RasPlan
```

### Initialize a project (single project)
```python
# Basic initialization using default HEC-RAS location (on C: drive)
init_ras_project(r"/path/to/project", "6.5")

# Specifying a custom path to Ras.exe (useful if HEC-RAS is not installed on C: drive)
init_ras_project(r"/path/to/project", r"D:/Programs/HEC/HEC-RAS/6.5/Ras.exe")
```

### Initialize a project (multiple projects)
```python
your_ras_project = RasPrj()
init_ras_project(r"/path/to/project", "6.5", ras_object=your_ras_project)
```

## Accessing Plan, Unsteady and Boundary Conditions Dataframes
Using the default 'ras" object, othewise substitute your_ras_project for muli-project scripts
```
print("\nPlan Files DataFrame:")
ras.plan_df
```
```
print("\nFlow Files DataFrame:")
ras.flow_df
```
```
print("\nUnsteady Flow Files DataFrame:")
ras.unsteady_df
```
```
print("\nGeometry Files DataFrame:")
ras.geom_df
```
```
print("\nBoundary Conditions DataFrame:")
ras.boundaries_df
```
```
print("\nHDF Entries DataFrame:")
ras.get_hdf_entries()
```



### Execute a single plan
```
RasCmdr.compute_plan("01", dest_folder=r"/path/to/results", overwrite_dest=True)
```

### Execute plans in parallel
```
results = RasCmdr.compute_parallel(
    plan_number=["01", "02"],
    max_workers=2,
    num_cores=2,
    dest_folder=r"/path/to/results",
    overwrite_dest=True
)
```

### Modify a plan
```
RasPlan.set_geom("01", "02")
```

### Execution Modes

RAS Commander provides multiple methods for executing HEC-RAS plans:

#### Command-Line Execution (HEC-RAS 5.0+)

`RasCmdr.compute_plan()` owns the version-specific command layout. HEC-RAS 5.x
uses the project-first form and runs the project's current plan; ras-commander
sets the requested plan current before launch. HEC-RAS 6.0+ uses the explicit
`-c`, project, and plan form. For unattended Windows runs, the Terms and
Conditions of Use must be accepted for the exact installed release and current
user; a definitively unaccepted release fails preflight before launch. A
model's features may still require a newer HEC-RAS release independently of
the command layout.

**Single Plan Execution:**
```python
# Execute a single plan
success = RasCmdr.compute_plan("01", dest_folder=r"/path/to/results")
print(f"Plan execution {'successful' if success else 'failed'}")
```

**Sequential Execution of Multiple Plans:**
```python
# Execute multiple plans in sequence in a test folder
results = RasCmdr.compute_test_mode(
    plan_number=["01", "02", "03"],
    dest_folder_suffix="[Test]"
)
for plan, success in results.items():
    print(f"Plan {plan}: {'Successful' if success else 'Failed'}")
```

**Parallel Execution of Multiple Plans:**
```python
# Execute multiple plans concurrently
results = RasCmdr.compute_parallel(
    plan_number=["01", "02", "03"],
    max_workers=3,
    num_cores=2
)
for plan, success in results.items():
    print(f"Plan {plan}: {'Successful' if success else 'Failed'}")
```

**Smart Execution Skip** (NEW in v0.88.0):
```python
# Default: Smart skip - automatically skips if results are current
RasCmdr.compute_plan("01")  # Skips if HDF newer than inputs
# Logs: "Skipping plan 01: Plan 01 hdf results are current (not older than Model.p01, ...)"

# Force re-run even if current
RasCmdr.compute_plan("01", force_rerun=True)  # Always executes

# Force complete geometry reprocessing
RasCmdr.compute_plan("01", force_geompre=True)  # Clears caches in place; always executes

# Efficiency: 10 plans, only 2 modified → 80% time savings
RasCmdr.compute_parallel(["01", ..., "10"])  # Runs only modified plans
```

#### Legacy COM Interface Execution (HEC-RAS 3.x-6.x)

**For older HEC-RAS versions**, use the RasControl class:

```python
# Initialize with version
init_ras_project(project_path, "4.1")  # or "41", "5.0.6", "506", "7.0", etc.

# Run a plan (auto-sets as current, blocks until complete)
success, messages = RasControl.run_plan("02")

# Extract steady state results
df_steady = RasControl.get_steady_results("02")
print(f"Extracted {len(df_steady)} rows with {df_steady['profile'].nunique()} profiles")

# Extract unsteady time series (includes "Max WS" special timestep)
df_unsteady = RasControl.get_unsteady_results("01", max_times=20)
times = RasControl.get_output_times("01")
```

**Key RasControl Features:**
- Uses plan numbers, not file paths (ras-commander style)
- Automatically sets current plan before operations
- Supports steady AND unsteady extraction
- Works with versions 3.1, 4.1, 5.0.x, 6.0, 6.3, 6.6
- Open-operate-close pattern (no HEC-RAS window left open)
- Perfect for version migration validation

### Working with Multiple Projects

RAS Commander allows working with multiple HEC-RAS projects simultaneously:

```python
# Initialize multiple projects
project1 = RasPrj()
init_ras_project(path1, "7.0", ras_object=project1)
project2 = RasPrj()
init_ras_project(path2, "7.0", ras_object=project2)

# Perform operations on each project
RasCmdr.compute_plan("01", ras_object=project1, dest_folder=folder1)
RasCmdr.compute_plan("01", ras_object=project2, dest_folder=folder2)

# Compare results between projects
print(f"Project 1: {project1.project_name}")
print(f"Project 2: {project2.project_name}")

# Always specify the ras_object parameter when working with multiple projects
# to avoid confusion with the global 'ras' object
```

This is useful for comparing different river systems, running scenario analyses across multiple watersheds, or managing a suite of related models.

#### Core HEC-RAS Automation Classes

- `RasPrj`: Manages HEC-RAS projects, handling initialization and data loading
- `RasCmdr`: Handles execution of HEC-RAS simulations via command line
- `RasControl`: Legacy version support via COM interface for HEC-RAS 3.x-6.x
- `RasPlan`: Provides functions for modifying and updating plan files
- `RasGeo`: Handles 2D Manning's n land cover operations
- `RasGeometry`: **NEW** Comprehensive 1D geometry parsing (cross sections, storage, connections)
- `RasGeometryUtils`: **NEW** Geometry parsing utilities (FORTRAN fixed-width, count interpretation)
- `RasBreach`: Dam breach parameter modification in plan files
- `RasUnsteady`: Manages unsteady flow file operations
- `RasUtils`: Contains utility functions for file operations and data management
- `RasMap`: Parses RASMapper configuration files, automates floodplain mapping, and manages calculated layers (WSE comparison)
- `RasExamples`: Manages and loads HEC-RAS example projects

#### HDF Data Access Classes
- `HdfBase`: Core functionality for HDF file operations
- `HdfBndry`: Enhanced boundary condition handling
- `HdfMesh`: Comprehensive mesh data management
- `HdfPlan`: Plan data extraction and analysis
- `HdfResultsMesh`: Advanced mesh results processing
- `HdfResultsPlan`: Plan results analysis
- `HdfResultsXsec`: Cross-section results processing
- `HdfStruc`: Structure data and SA/2D connection management
- `HdfResultsBreach`: **NEW** Dam breach results extraction from HDF files
- `HdfHydraulicTables`: **NEW** Cross section property tables (HTAB) for rating curves
- `HdfPipe`: Pipe network analysis tools
- `HdfPump`: Pump station analysis capabilities
- `HdfFluvialPluvial`: Fluvial-pluvial boundary analysis
- `HdfPlot` & `HdfResultsPlot`: Specialized plotting utilities

### Project Organization Diagram

```
ras_commander
├── .claude/                # Claude Code cognitive infrastructure
│   ├── agents/             # Domain specialist definitions
│   ├── skills/             # Workflow templates
│   └── rules/              # Auto-loaded coding patterns
├── examples
│   └── [Example Notebooks](https://github.com/gpt-cmdr/ras-commander/tree/main/examples)
├── ras_commander
│   ├── __init__.py
│   ├── _version.py
│   ├── Decorators.py
│   ├── LoggingConfig.py
│   ├── RasCmdr.py
│   ├── RasExamples.py
│   ├── RasGeo.py
│   ├── RasPlan.py
│   ├── RasPrj.py
│   ├── RasUnsteady.py
│   ├── RasUtils.py
│   ├── HdfBase.py
│   ├── HdfBndry.py
│   ├── HdfMesh.py
│   ├── HdfPlan.py
│   ├── HdfResultsMesh.py
│   ├── HdfResultsPlan.py
│   ├── HdfResultsXsec.py
│   ├── HdfStruc.py
│   ├── HdfPipe.py
│   ├── HdfPump.py
│   ├── HdfFluvialPluvial.py
│   ├── HdfPlot.py
│   └── HdfResultsPlot.py
├── docs/                   # Documentation source (MkDocs)
├── .gitignore
├── LICENSE
├── README.md
├── mkdocs.yml
├── pyproject.toml
├── setup.py
```

### Accessing HEC Examples through RasExamples

The `RasExamples` class provides functionality for quickly loading and managing HEC-RAS example projects. This is particularly useful for testing and development purposes.  All examples in the ras-commander repository currently utilize HEC example projects to provide fully running scripts and notebooks for end user testing, demonstration and adaption. 

Key features:
- Download and extract HEC-RAS example projects
- List available project categories and projects
- Extract specific projects for use
- Manage example project data efficiently

Example usage:
from ras_commander import RasExamples

```
categories = ras_examples.list_categories()
projects = ras_examples.list_projects("Steady Flow")
extracted_paths = ras_examples.extract_project(["Bald Eagle Creek", "Muncie"])
```

The RasExamples class is used to provide an alternative to traditional unit testing, with example notebooks doubling as tests and in-context examples for the end user.  This increases interpretability by LLM's, reducing hallucinations.  

### RasPrj

The `RasPrj` class is central to managing HEC-RAS projects within the ras-commander library. It handles project initialization, data loading, and provides access to project components.

Key features:
- Initialize HEC-RAS projects
- Load and manage project data (plans, geometries, flows, etc.)
- Provide easy access to project files and information

Note: While a global `ras` object is available for convenience, you can create multiple `RasPrj` instances to manage several projects simultaneously.

Example usage:
```
from ras_commander import RasPrj, init_ras_project
```

#### Using the global ras object
```
init_ras_project("/path/to/project", "6.5")
```

#### Creating a custom RasPrj instance
```
custom_project = RasPrj()
init_ras_project("/path/to/another_project", "6.5", ras_instance=custom_project)
```

### RasHdf

The `RasHdf` class provides utilities for working with HDF files in HEC-RAS projects, enabling easy access to simulation results and model data.

Example usage:

```python
from ras_commander import RasHdf, init_ras_project, RasPrj

# Initialize project with a custom ras object
custom_ras = RasPrj()
init_ras_project("/path/to/project", "6.5", ras_instance=custom_ras)

# Get runtime data for a specific plan
plan_number = "01"
runtime_data = RasHdf.get_runtime_data(plan_number, ras_object=custom_ras)
print(runtime_data)
```
This class simplifies the process of extracting and analyzing data from HEC-RAS HDF output files, supporting tasks such as post-processing and result visualization.

#### Infrastructure Analysis
```python
from ras_commander import HdfPipe, HdfPump

# Analyze pipe network
pipe_network = HdfPipe.get_pipe_network(hdf_path)
conduits = HdfPipe.get_pipe_conduits(hdf_path)

# Analyze pump stations
pump_stations = HdfPump.get_pump_stations(hdf_path)
pump_performance = HdfPump.get_pump_station_summary(hdf_path)
```

#### Advanced Results Analysis
```python
from ras_commander import HdfResultsMesh

# Get maximum water surface and velocity
max_ws = HdfResultsMesh.get_mesh_max_ws(hdf_path)
max_vel = HdfResultsMesh.get_mesh_max_face_v(hdf_path)

# Visualize results
from ras_commander import HdfResultsPlot
HdfResultsPlot.plot_results_max_wsel(max_ws)
```

#### Fluvial-Pluvial Analysis
```python
from ras_commander import HdfFluvialPluvial

boundary = HdfFluvialPluvial.calculate_fluvial_pluvial_boundary(
    hdf_path,
    delta_t=12  # Time threshold in hours
)
```

## Examples

Check out the examples in the repository to learn how to use RAS Commander:

### Project Setup
- `100_using_ras_examples.ipynb`: Download and extract HEC-RAS example projects
- `101_project_initialization.ipynb`: Initialize HEC-RAS projects and explore their components

### File Operations
- `103_plan_and_geometry_operations.ipynb`: Clone and modify plan and geometry files
- `300_unsteady_flow_operations.ipynb`: Extract and modify boundary conditions
- `104_plan_parameter_operations.ipynb`: Retrieve and update plan parameters

### Execution Modes
- `110_single_plan_execution.ipynb`: Execute a single plan with specific options
- `111_executing_plan_sets.ipynb`: Different ways to specify and execute plan sets
- `112_sequential_plan_execution.ipynb`: Run multiple plans in sequence
- `113_parallel_execution.ipynb`: Run multiple plans in parallel

### Legacy Version Support
- `121_legacy_hecrascontroller_and_rascontrol.ipynb`: Using RasControl for HEC-RAS 3.x-6.x via COM interface

### Advanced Operations
- `102_multiple_project_operations.ipynb`: Work with multiple HEC-RAS projects simultaneously

These examples demonstrate practical applications of RAS Commander for automating HEC-RAS workflows, from basic operations to advanced scenarios.

## Documentation

For detailed usage instructions and API documentation, visit the **[RAS Commander Documentation](https://rascommander.info/ras/)**:

- [Installation Guide](https://rascommander.info/ras/getting-started/installation/)
- [Quick Start](https://rascommander.info/ras/getting-started/quickstart/)
- [User Guide](https://rascommander.info/ras/user-guide/overview/)
- [API Reference](https://rascommander.info/ras/api/)

## Future Development

The ras-commander library is an ongoing project embodying LLM Forward engineering principles. Future plans include:

- Integration of more advanced LLM-assisted features while maintaining professional oversight
- Expansion of HMS and DSS functionalities through community-driven development
- Enhanced verifiability and interpretability features for engineering review
- Community-driven development of new modules following LLM Forward best practices

See [LLM Forward Development Philosophy](https://rascommander.info/ras/development/llm-development/) for contribution guidelines.

## Related Resources

- [HEC-Commander Blog](https://github.com/gpt-cmdr/HEC-Commander/tree/main/Blog)
- [GPT-Commander YouTube Channel](https://www.youtube.com/@GPT_Commander)
- [ChatGPT Examples for Water Resources Engineers](https://github.com/gpt-cmdr/HEC-Commander/tree/main/ChatGPT%20Examples)


## Style Guide

This project follows a specific style guide to maintain consistency across the codebase. Please refer to the [Contributing Guide](https://rascommander.info/ras/development/contributing/) for details on coding conventions, documentation standards, and best practices.

## Cite and Support RAS Commander

Using RAS Commander? Please consider citing the library in published work or
mentioning it when sharing results. Citations recognize RAS Commander and its
contributors and help sustain continued open-source development.

- [Citation, acknowledgment, and sharing guidance](https://rascommander.info/ras/cite/)
- [Structured citation metadata](CITATION.cff)
- [Release notes](docs/development/release-notes.md) (also summarized in [CHANGELOG.md](CHANGELOG.md))
- [Contribute reusable improvements upstream](CONTRIBUTING.md)

## Acknowledgments

RAS Commander is based on the HEC-Commander project's "Command Line is All You Need" approach, leveraging the HEC-RAS command-line interface for automation. The initial development of this library was presented in the HEC-Commander Tools repository. In a 2024 Australian Water School webinar, Bill demonstrated the derivation of basic HEC-RAS automation functions from plain language instructions. Leveraging the previously developed code and LLM Coding tools, the library was created. The primary tools used for this initial development were Anthropic's Claude, GPT-4, Google's Gemini Experimental models, and the Cursor LLM-Assisted Coding IDE -- especially CLI tools such as Claude Code and Codex.

Additionally, we would like to acknowledge the following notable contributions and attributions for open source projects which significantly influenced the development of RAS Commander:

1. Contributions: Sean Micek's `funkshuns`, `TXTure`, and `RASmatazz` libraries provided inspiration, code examples and utility functions which were adapted with LLM assistance for use in RAS Commander. `funkshuns` 0.1.2 on PyPI carries no separate license file; Sean granted explicit permission to adapt and redistribute the helper under RAS Commander's MIT license (see [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)). Sean has also contributed heavily to:

- Development of additional HDF functions for detailed analysis and mapping of HEC-RAS results within the RasHdf class.
- Development of the prototype `RasCmdr` class for executing HEC-RAS simulations.

2. Attribution: The [`pyHMT2D`](https://github.com/psu-efd/pyHMT2D/) project by Xiaofeng Liu, which provided insights into HDF file handling methods for HEC-RAS outputs.  Many of the functions in the [Ras_2D_Data.py](https://github.com/psu-efd/pyHMT2D/blob/main/pyHMT2D/Hydraulic_Models_Data/RAS_2D/RAS_2D_Data.py) file were adapted with LLM assistance for use in RAS Commander. 

   Xiaofeng Liu, Ph.D., P.E.,    Associate Professor, Department of Civil and Environmental Engineering
   Institute of Computational and Data Sciences, Penn State University

3. Attribution: The [ffrd\rashdf'](https://github.com/fema-ffrd/rashdf) project by FEMA-FFRD (FEMA Future of Flood Risk Data) was incorporated, revised, adapted and extended in rascommander's RasHDF libaries (where noted). 

These acknowledgments recognize the contributions and inspirations that have helped shape RAS Commander, ensuring proper attribution for the ideas and code that have influenced its development. License texts and notices for each adapted third-party source (`rashdf`, `pyHMT2D`, `pydsstools`, `rivia`, `dssrip2`, ras2fim-2D, and `funkshuns`) are reproduced in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

4. Chris Goodell, "Breaking the HEC-RAS Code" - Studied and used as a reference for understanding the inner workings of HEC-RAS, providing valuable insights into the software's functionality and structure.

5. [HEC-Commander Tools](https://github.com/gpt-cmdr/HEC-Commander) - Inspiration and initial code base for the development of RAS Commander.

6. Attribution: Glenn Heistand's `ras-agent` (CHAMP -- Illinois State Water Survey) -- an automated HEC-RAS pipeline that converts pour points into flood maps. The ras-agent pipeline's Linux execution patterns (`runner.py`), HDF results extraction (`results.py`), and Cloud-Optimized GeoTIFF rasterization directly informed the development of several ras-commander methods including `RasCmdr.compute_plan_linux()`, `HdfResultsMesh.get_mesh_max_depth()`, `HdfResultsMesh.export_max_depth_raster()`, `RasUtils.dos2unix()`, and `HdfBase.strip_results()`.

7. Attribution and Contribution: Gyan Basyal's [`pydsstools`](https://github.com/gyanz/pydsstools) and [`rivia`](https://github.com/gyanz/rivia) packages. Gyan's pydsstools was particularly influential in ras-commander's DSS handling approach -- its cross-version DSS6/DSS7 support philosophy, HEC epoch time conversion pattern, catalog-based lazy loading design, and TimeSeriesContainer wrapping informed the architecture of ras-commander's `RasDss` module. Gyan's rivia package (licensed **Apache-2.0**; used with the author's explicit permission) is the source of the StoreAllMaps approach implemented in the ras-commander RasProcess module. Rivia's elegant spatial, profile, velocity, and flow query functions also provided the conceptual basis for `HdfResultsQuery`. We gratefully acknowledge Gyan and WEST Consultants, Inc., credited by Rivia's license. See [Related Hydraulic Python Libraries](https://rascommander.info/ras/about/related-libraries/) for comparisons and companion-library examples.

8. Attribution: Michael Koohafkan's [`dssrip2`](https://github.com/mkoohafkan/dssrip2) (MIT) -- an R package for reading and writing HEC-DSS files. The dssrip2 project's HEC Monolith JAR download and management approach was directly replicated in ras-commander's `_hec_monolith.py` module, including the Maven artifact specifications, platform-specific native library handling, and automatic download/cache strategy. This enabled ras-commander to provide a pure-Python DSS reading capability via the same Java bridge architecture that dssrip2 pioneered for R.

## Official RAS Commander AI-Generated Songs:

[No More Wait and See (Bluegrass)](https://suno.com/song/16889f3e-50f1-4afe-b779-a41738d7617a)  
  
  
[No More Wait and See (Cajun Zydeco)](https://suno.com/song/4441c45d-f6cd-47b9-8fbc-1f7b277ee8ed)  
  
## Other Resources

Notebook version of RAS-Commander: [RAS-Commander Notebook in the HEC-Commander Tools Repository](https://github.com/gpt-cmdr/HEC-Commander/tree/main/RAS-Commander)  

Youtube Tutorials for HEC-Commander Tools and RAS-Commander: [GPT-Commander on YouTube](https://www.youtube.com/@GPT_Commander/videos)

## Partner with CLB Engineering

**For Agencies & Government Organizations:** CLB Engineering Corporation created ras-commander and developed the LLM Forward approach. [Contact CLB](https://clbengineering.com/) about HEC-RAS workflow automation for your organization.

**For Engineering Firms:** CLB Engineering partners on H&H proposals and joint ventures, using the ras-commander and hms-commander libraries for model development, calibration, and QA/QC workflows.

**Building on RAS Commander?** Please consider acknowledging the library in
products and workflows, citing it in published work, or mentioning it when
sharing results. See the [citation and sharing guide](https://rascommander.info/ras/cite/)
for copy-ready language. Agents helping prepare published work are encouraged
to suggest a RAS Commander software citation.

## Contributing

We welcome contributions! Please see our [Contributing Guide](CONTRIBUTING.md) for details on how to submit pull requests, report issues, and suggest improvements.

## LICENSE

This software is released under the MIT license. RAS Commander is a free and open-source project of [CLB Engineering Corporation](https://clbengineering.com/).

### License and third-party dependencies

RAS Commander's own code is MIT-licensed. On Windows x64 and Linux x86_64, the
default installation also installs [`taudem-fast`](https://github.com/gpt-cmdr/TauDEM-fast),
which is licensed **GPL-3.0-only**. `RasTauDem` runs the `taudem-fast`
executable only as a separate subprocess; RAS Commander never imports, links,
or vendors its code. Run `pip uninstall taudem-fast` if you do not want it;
only TauDEM-based delineation (`RasTauDem`) depends on it. The native engines
(`ras-commander-fast-*`) are separate MIT-licensed packages; `ras-commander-fast-map`
and `ras-commander-fast-dss` also include BSD-licensed components, and
`ras-commander-fast-map` a BSL-1.0 component. Adapted code
from `rashdf`, `pyHMT2D`, and `dssrip2` (MIT), ras2fim-2D (BSD-3-Clause), and
`funkshuns` (used with the author's permission), and design influences from
`rivia` (Apache-2.0) and `pydsstools` (MIT), are credited in
[Acknowledgments](#acknowledgments), with license texts in
[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md). See
[Third-Party Licenses](https://rascommander.info/ras/development/third_party_licenses/)
for the full list.

## Contact

For questions, suggestions, or support, please contact:
William Katzenmeyer, P.E., C.F.M. - info@clbengineering.com
[CLB Engineering Corporation](https://clbengineering.com/) | [LLM Forward Engineering](https://clbengineering.com/llm-forward)





