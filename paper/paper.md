---
title: 'ras-commander: An inspectable Python API for reproducible HEC-RAS automation, analysis, and scalable execution'
tags:
  - Python
  - Rust
  - HEC-RAS
  - hydraulic modeling
  - flood inundation mapping
  - reproducible workflows
  - high-performance computing
authors:
  - name: William M. Katzenmeyer
    orcid: 0009-0009-3288-8204
    corresponding: true
    affiliation: 1
affiliations:
  - name: CLB Engineering Corporation, United States
    index: 1
date: 9 December 2026
bibliography: paper.bib
---

# Summary

The Hydrologic Engineering Center's River Analysis System (HEC-RAS) simulates
river, floodplain, and hydraulic-structure behavior in one and two dimensions
and is widely used for flood studies in the United States [@hecras70ref].
Its desktop interface suits interactive model development, but repeated
simulations, parameter studies, and large result extractions require
substantial manual coordination. `ras-commander` [@rascommander] is an
open-source Python library that makes these operations scriptable while the
ordinary HEC-RAS project remains the engineering record. It inventories a
project into pandas tables [@mckinney2010], edits native model files, runs
HEC-RAS locally, in parallel, in Linux containers, or under Slurm with
Apptainer [@kurtzer2017], and returns hydraulic and spatial results as pandas,
GeoPandas, or xarray objects [@geopandas; @hoyer2017]. Every automated change
can still be opened and reviewed in the HEC-RAS desktop tools.

Recent versions, including 0.126.0, add optional native engines written in
Rust for HDF5 results, HEC-DSS files, and two-dimensional inundation mapping.
The engines are checked against output from HEC software, and the HDF engine
falls back to a reference implementation for any read it refuses, so the same
API can serve studies that involve many large two-dimensional models. Model
selection, parameter suitability, and interpretation remain the responsibility
of a qualified practitioner.

# Statement of need

HEC-RAS projects combine linked text files, HDF5 geometry and results, RASMapper
configuration, terrain, and sometimes HEC-DSS time series. Automation therefore
requires more than starting an executable: a workflow must resolve the active
plan and its dependencies, keep project references consistent, detect
version-specific data layouts, and expose results without silently changing
their hydraulic meaning. Earlier automation commonly used the Windows COM
controller [@goodell2014; @dysarz2018], which remains useful for legacy models,
but modern two-dimensional projects also require direct handling of HDF5 and
RASMapper-era data.

Scale adds a second need. Regional inundation mapping, reuse of FEMA Base
Level Engineering models, calibration, and Monte Carlo studies can require
hundreds of runs of large two-dimensional models. In such studies, results
extraction and Windows-only execution become the practical bottlenecks, and
provenance across inputs, HEC-RAS versions, and outputs becomes hard to keep.

`ras-commander` addresses both needs with one maintained API. Project
initialization populates DataFrames for plans, geometry, boundaries, and map
resources, which supply stable identifiers and resolved paths to downstream
functions. Its design follows LLM Forward Civil Engineering, an approach
developed by the author [@llmforward]: recurring engineering scripts are
distilled into generalizable, open-source, inspectable functions that expose
the underlying complexity of HEC-RAS to power users, rather than one-off
scripts bolted onto a graphical interface. Coding agents may help with that
distillation, while a licensed engineer remains in responsible charge of every
work product.

# State of the field

Several open-source projects automate parts of HEC-RAS work. The
HECRASController COM interface, documented by @goodell2014 and applied from
Python by @dysarz2018, controls installed Windows versions of HEC-RAS; `PyRAS`
[@pyras] and `raspy` [@raspy] wrap it in Python and share its platform and
version limits. `rashdf` [@rashdf], from FEMA's Future of Flood Risk Data
program, reads HEC-RAS geometry and plan HDF files into GeoDataFrames.
`pyHMT2D` [@pyhmt2d] provides tools for several two-dimensional models,
including HEC-RAS and SRH-2D. NOAA's `ras2fim` [@ras2fim] and Dewberry's
`ripple1d` [@ripple1d] are pipelines that turn one-dimensional HEC-RAS models
into inundation libraries and rating curves for the National Water Model.
`pydsstools` [@pydsstools] and `dssrip2` [@dssrip2] read and write HEC-DSS
files from Python and R, and `rivia` [@rivia] provides spatial queries of
HEC-RAS results. HEC-Commander [@heccommander], an earlier notebook collection
by the same author, demonstrated headless command-line execution of HEC-RAS
and HEC-HMS.

These tools are complementary, and `ras-commander` adapts code or design ideas
from several of them, with attribution in the source and documentation. Its
scope differs: one API covers the lifecycle of an existing HEC-RAS project,
including inventory, authoring, execution on several platforms, qualified
native engines, results, mapping, and model checks, while `RasControl` keeps
COM access for legacy projects. Its `sources` catalogs also list `ras2fim`
products among the published model sources.

# Software design

The architecture has five layers (Figure \ref{fig:architecture}). The
*project state* layer (`RasPrj`, `init_ras_project()`) builds the project
DataFrames. The *authoring* layer (`RasPlan`, `RasGeometry`, `RasUnsteady`,
`RasMap`, and terrain modules) edits plans, boundaries, geometry, land cover,
and RASMapper configuration. The *execution* layer (`RasCmdr`, `RasPreprocess`,
`RasRestart`, `RasControl`) runs HEC-RAS on Windows, through `RasDocker` with
Wine preprocessing and native Linux unsteady computation, or through `RasSlurm`
and `RasApptainer` on clusters; published container image pairs cover HEC-RAS
6.5, 6.6, and 7.0.1. The *results and analysis* layer covers HDF results,
`RasDss`, `RasFim` mapping, `RasCheck` model checks based on FEMA guidance and
the HEC-RAS manuals, `HdfFluvialPluvial` boundary delineation, `RasMonteCarlo`
and `RasCalibrate`, and subdomain extraction with `RasSubdomain`,
`RasBreakout1D`, and `RasBreakout2D`. The *data sources* layer covers USGS
observations, AORC [@fall2023], MRMS [@zhang2016], HRRR [@dowell2022], and
NOAA Atlas 14 precipitation, and catalogs of federal, state, and county models.

![The five `ras-commander` layers, the qualification gate for native engines, and the HEC-RAS project record. HEC-RAS remains the reference solver, and native project files remain reviewable in its desktop tools.\label{fig:architecture}](architecture.png)

The public API uses static methods and DataFrame contracts, so each operation
names its inputs explicitly and its state can be inspected. The native engines
are separate, permissively licensed packages (MIT; `ras-commander-fast-map` and
`ras-commander-fast-dss` also include BSD-licensed components, and
`ras-commander-fast-map` a BSL-1.0 component) installed as versioned
dependencies. In the
default `auto` mode, `ras-commander-fast-hdf` serves HDF5 reads and passes any
read it refuses to the h5py reference implementation [@h5py]. Its public
methods matched that implementation on 201 method cases across 137 HEC-RAS
5.x--7.x files, and a versioned corpus of HEC-RAS HDF test files with expected
values is published for other readers [@hdfcorpus]. `ras-commander-fast-dss`
reads and writes DSS6 and DSS7 files without Java, and
`ras-commander-fast-map` produces depth and water-surface rasters for
two-dimensional cells. An opt-in mesh engine is used automatically only after
`RasEngineQualification` has compared its output with HEC-RAS on the user's
own project. The companion `ras-commander-fast-preprocess` and
`ras-commander-fast-unsteady` packages are actively developed, qualification-gated
research engines; they are experimental, not for regulatory use, and are not
HEC software.

`ras-commander` is MIT-licensed. On x64 Windows and Linux its default
installation also installs `taudem-fast`, a GPL-3.0-only Rust port of TauDEM
[@tarboton1997], which `ras-commander` runs strictly as a separate subprocess;
it never imports, links, or vendors that code.

Reading and analysis run on Windows, Linux, and macOS. Computation requires
HEC-RAS on Windows or Linux or the published container images. The repository
contains 775 test modules, which pytest markers divide into offline tests and
opt-in tiers that need real HEC-RAS runs, external services, or remote
transports. A self-hosted Windows workflow runs the offline tier. The 147
example notebooks use official HEC example projects where practical, and most
retain their executed outputs.

# Research impact statement

`ras-commander` supports research in which many internally consistent HEC-RAS
runs must be generated and compared. The author has used it to build public
example workflows for Manning's roughness calibration, Monte Carlo uncertainty
analysis, mesh-resolution sensitivity, historical precipitation events
compared with USGS observations, benefit and adverse-impact areas, and
regional two-dimensional inundation mapping. In these workflows the package
automates data movement and repeated calculations; it does not decide whether
a parameter range, boundary condition, or alternative is professionally
acceptable.

Two public datasets support this work: the HEC-RAS HDF test corpus for the
native HDF engine and third-party readers [@hdfcorpus] and a sample Base Level
Engineering model [@blesample]. Open-source projects build on the library, including
`hms-commander` for HEC-HMS, a Model Context Protocol server, a QGIS plugin,
and an ArcGIS Pro toolbox. The project has been developed in public since
2024, with 134 releases on the Python Package Index as of version 0.126.0, and
was introduced to floodplain managers at the 2024 conference of the
Association of State Floodplain Managers [@katzenmeyer2024].

# AI usage disclosure

Large language model coding agents, principally Anthropic Claude through
Claude Code and OpenAI models through ChatGPT and Codex, were used throughout
development from 2024 to December 2026 for code drafting, refactoring,
documentation, test generation, and independent review. From July to
December 2026, coding agents coordinated by multi-agent orchestration tools
also drafted much of the Rust code for the native engines and their
qualification harnesses. Model versions changed over this period and were not
recorded for every contribution, so the repository does not support an exact
per-commit model inventory. No native engine is used automatically because an
agent reported it correct: each is gated by comparison evidence against
output from HEC software, and the reference implementation remains available. Agents follow the
same public APIs, tests, and validation practices as human contributors. The
author made the architecture and design decisions and reviewed the changes.
Anthropic Claude Sonnet 5.5, through Claude Code, drafted this revision of
the manuscript from a written audit of the repository, and the author
reviewed, fact-checked, and approved all text.

# Acknowledgements

The author thanks CLB Engineering Corporation for supporting development, and
Jacob Beatty for sustained code contributions. Mallory Rodrigue also
contributed code. Sean Micek contributed prototype
execution and HDF functions and utilities that were adapted into the library.
The HDF interfaces adapt code from `rashdf` by FEMA's Future of Flood Risk
Data program and from `pyHMT2D` by Xiaofeng Liu. Gyan Basyal and WEST
Consultants, Inc. (`pydsstools`, `rivia`) and Michael Koohafkan (`dssrip2`)
informed the DSS and results-query designs, David Tarboton created TauDEM, and
Glenn Heistand's work informed the Linux execution patterns. The U.S. Army
Corps of Engineers Hydrologic Engineering Center makes HEC-RAS, its
documentation, and example projects publicly available. The design approach,
LLM Forward Civil Engineering (https://clbengineering.com/llm-forward), was
developed by William M. Katzenmeyer, P.E., C.F.M. No external research grant
funded this work.

# References
