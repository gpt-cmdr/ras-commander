---
title: 'ras-commander: Reproducible hydraulic modeling workflows with HEC-RAS'
tags:
  - Python
  - Rust
  - HEC-RAS
  - hydraulic modeling
  - flood inundation mapping
  - reproducible workflows
authors:
  - name: William M. Katzenmeyer
    orcid: 0009-0009-3288-8204
    corresponding: true
    affiliation: 1
affiliations:
  - name: CLB Engineering Corporation, United States
    index: 1
date: 11 December 2026
bibliography: paper.bib
---

# Summary

The Hydrologic Engineering Center's River Analysis System (HEC-RAS) simulates
flow through rivers, floodplains, and hydraulic structures [@hecras70ref].
RAS Commander is an open-source Python library for preparing HEC-RAS plans,
running simulations, and analyzing their results [@rascommander]. It
organizes model files into tables, automates edits and batch runs, and
extracts hydraulic results for analysis and inundation mapping. The HEC-RAS
project files remain the model record and can be inspected in the desktop
application.

`ras-commander` is an independent open-source project and is not affiliated
with, endorsed by, or supported by the Hydrologic Engineering Center (HEC)
or the U.S. Army Corps of Engineers (USACE). Results require engineering
judgment under statutory responsible charge wherever applicable.

# Statement of need

A hydraulic model can combine text inputs, HDF5 geometry and results,
terrain, RAS Mapper settings, and time series in the Hydrologic Engineering
Center Data Storage System (HEC-DSS). A script that launches the solver
still has to identify the active plan, trace its file references, and
associate each result with the scenario that produced it. Copying models by
hand across a sensitivity or calibration study makes those associations
harder to audit. Regional studies add large result files and runs that must
be distributed across workstations or cluster jobs.

RAS Commander is intended for hydraulic engineers and researchers who need
to repeat such studies with inspectable inputs and outputs. By giving each
operation explicit project and plan inputs, it lets users review scenario
changes and compare model responses within the same workflow.

# State of the field

The Windows Component Object Model (COM) controller has long supported
scripted HEC-RAS execution [@dysarz2018]. `rashdf` reads HEC-RAS geometry
and results into spatial tables, and `pyHMT2D` provides tools for several
two-dimensional hydraulic models [@rashdf; @pyhmt2d]. NOAA's `ras2fim`
produces inundation libraries and rating curves, while Dewberry's
`ripple1d` repurposes one-dimensional models for automated inundation
mapping [@ras2fim; @ripple1d]. `pydsstools` and `dssrip2` provide Python
and R interfaces for HEC-DSS [@pydsstools; @dssrip2].

RAS Commander brings model inventory, authoring, execution, and result
analysis together around a common project representation. It retains
legacy COM access through `RasControl` and credits adapted upstream
implementations in its source and documentation.

# Software design

`RasPrj` resolves file references into pandas DataFrames [@mckinney2010].
Downstream operations use the same plan and geometry identifiers, so a
study can inspect selected inputs before execution and match outputs to the
corresponding scenarios. The library works with the existing project layout
and file formats. This choice preserves desktop review and leaves layout
differences between HEC-RAS versions visible to readers and their tests.

Figure \ref{fig:architecture} shows how project state connects authoring,
execution, results, and data acquisition. `RasCmdr` coordinates local
and parallel runs. `RasDocker` can pair Wine preprocessing with Linux
unsteady computation, and `RasSlurm` and `RasApptainer` support cluster
execution. The `ras_commander.sources` catalogs identify published models.
Forcing inputs include the Analysis of Record for Calibration (AORC),
Multi-Radar Multi-Sensor (MRMS) precipitation estimates, and High-Resolution
Rapid Refresh (HRRR) forecasts [@fall2023; @zhang2016; @dowell2022].

![Project state connects input preparation, execution, analysis, and data acquisition. The Rust components have distinct defaults and qualification paths. HEC-RAS project files remain available for desktop review.\label{fig:architecture}](architecture.png)

Rust components are installed separately from the Python source. The base
installation selects `ras-commander-fast-hdf` on supported CPython
platforms. Automatic HDF5 reads use the native reader where eligible and
fall back to h5py for unsupported or failed reads. `RasFim` uses
`ras-commander-fast-map` as an optional mapping dependency for depth and
water surface elevation rasters. In `RasDss`, the
`ras-commander-fast-dss` backend reads and writes supported DSS6 and DSS7
records without a JVM and is the default where it is installed; the Java
backend remains selectable.

HEC-RAS supplies the default meshing, geometry preprocessing, and hydraulic
computation. `RasEngineQualification` compares the opt-in
`ras-commander-fast-mesh` output with HEC-RAS on a specific project.
An approval tied to the model inputs and engine identity can then enable
automatic selection for that project. The separately installed Rust
preprocessor and unsteady solver are experimental research tools.

RAS Commander is distributed under the MIT License, and its native companion
packages (such as `ras-commander-fast-hdf` and `ras-commander-fast-dss`) use
permissive open-source licenses (MIT, with permissive third-party notices in
compiled wheels). Its base installation on
Windows x64 and Linux x86-64 also installs `taudem-fast`, a separately licensed
GPL-3.0-only Rust port of TauDEM [@taudemfast; @tarboton1997]. The library
invokes its executable as a subprocess for terrain and watershed delineation.

William M. Katzenmeyer, P.E., C.F.M., developed the project's LLM Forward Civil
Engineering approach [@llmforward]. Repeated modeling tasks become reusable
functions with explicit inputs, inspectable outputs, and tests. Engineers
and coding agents can use the same interfaces while engineers review modeling
assumptions and evaluate whether the results are suitable for their purpose.

# Research impact statement

The public [roughness calibration notebook](https://github.com/gpt-cmdr/ras-commander/blob/main/examples/220_calibration_workflow.ipynb)
shows how parameter changes, model runs, and observed data can be compared
in one record. The [Monte Carlo example](https://github.com/gpt-cmdr/ras-commander/blob/main/examples/117_monte_carlo_uncertainty.ipynb)
demonstrates how repeated plans support uncertainty analysis, and the
[mesh-sensitivity example](https://github.com/gpt-cmdr/ras-commander/blob/main/examples/230_mesh_sensitivity_analysis.ipynb)
varies mesh resolution to examine its effect on results. These examples
provide starting points for investigating whether a model response is
sensitive to a parameter or discretization choice.

The archived HEC-RAS HDF test corpus provides input files and expected
results for checking HDF readers [@hdfcorpus]. The archived Upper San Antonio
Base Level Engineering sample provides a publicly accessible model for
testing file handling and repeatable execution [@blesample]. Together, the
examples and datasets let researchers inspect methods, rerun comparisons,
and adapt the workflows to other projects. The repository's
[testing guide](https://github.com/gpt-cmdr/ras-commander/blob/main/TESTING.md)
identifies checks that can run offline and tests that require a HEC-RAS
installation, remote execution services, or external datasets. This lets a
reviewer start with file parsing and comparison checks and identify the
additional environment needed to reproduce a model run.

# AI usage disclosure

Anthropic Claude through Claude Code and OpenAI models through ChatGPT and
Codex assisted with software development, refactoring, test scaffolding,
and documentation. Coding agents also assisted with the Rust components and
the qualification harnesses. Model versions were recorded for some
contributions, including GPT-6.1-Sol through Codex. Claude Sonnet 5.5
through Claude Code assisted with the preceding paper draft. OpenAI
GPT-6.2-Sol through Codex in T3 Code drafted and checked this revision
against the source tree, reference metadata, and build tools.

The project maintainer made the architecture and engineering design
decisions. Maintainer review, automated tests, and comparisons against
reference implementations provide checks on AI-assisted work. The author
will review, edit, and validate this draft before submission.

# Acknowledgements

The author thanks CLB Engineering Corporation for supporting development,
Jacob Beatty and Mallory Rodrigue for code contributions, Sean Micek for
prototype execution and HDF tools, and the project's open-source
contributors. Implementations and ideas from FEMA's Future of Flood Risk
Data program, Xiaofeng Liu, Gyan Basyal and WEST Consultants, Michael
Koohafkan, David Tarboton, and Glenn Heistand informed the library. The
author thanks HEC for making HEC-RAS, its documentation, and its example
projects publicly available.

# References
