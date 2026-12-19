# Third-Party Licenses

RAS Commander (`ras-commander`) is released under the
[MIT License](https://github.com/gpt-cmdr/ras-commander/blob/main/LICENSE).
This page lists the licenses of the separately distributed packages it installs
or can install, and of the open-source projects whose code or designs it
adapts. It is a disclosure for users and reviewers, not legal advice.

## Default dependency with a copyleft license: `taudem-fast`

| Item | Detail |
|---|---|
| Package | [`taudem-fast`](https://pypi.org/project/taudem-fast/) ([source](https://github.com/gpt-cmdr/TauDEM-fast)), a Rust port of TauDEM |
| License | **GPL-3.0-only** |
| When it is installed | By default (`pip install ras-commander`) on Windows x64 and Linux x86_64, through the `taudem-fast` entry in `CORE_DEPENDENCIES` in `setup.py`. Other platforms do not receive it. |
| How RAS Commander uses it | `ras_commander.terrain.RasTauDem` locates the `taudem-fast` executable and runs it as a **separate subprocess**. RAS Commander never imports, links, or vendors `taudem-fast` code. |
| Underlying method | TauDEM flow-direction and upslope-area methods (Tarboton, 1997, [doi:10.1029/96WR03137](https://doi.org/10.1029/96WR03137)) |

RAS Commander's own source code remains MIT-licensed. If you redistribute an
environment or installer that contains the `taudem-fast` package, that package
carries its own GPL-3.0-only terms.

To run without it, uninstall the package (`pip uninstall taudem-fast`).
`RasTauDem` then uses a C++ TauDEM executable when one is found and otherwise
raises `TauDemNotFoundError`. Other modules reach a TauDEM engine only through
`RasTauDem`, for example `RasSubdomain` when it delineates stream links.
C++ TauDEM is also GPL-licensed software and is likewise run only as a
separate process.

## RAS Commander native engines

These Rust engines are separate packages from the same project. Each is loaded
through an optional, versioned dependency.

| Package | License (SPDX) | How it is installed |
|---|---|---|
| [`ras-commander-fast-hdf`](https://github.com/gpt-cmdr/ras-commander-fast-hdf) | MIT | Default dependency on Windows x64, Linux x86_64 and macOS arm64 |
| [`ras-commander-fast-map`](https://github.com/gpt-cmdr/ras-commander-fast-map) | MIT AND BSD-3-Clause AND BSD-2-Clause AND BSL-1.0 | `fim`, `fast-map`, `full` and `all` extras |
| [`ras-commander-fast-dss`](https://github.com/gpt-cmdr/ras-commander-fast-dss) | MIT AND BSD-3-Clause | `dss`, `dss-native` and `all` extras |
| [`ras-commander-fast-mesh`](https://github.com/gpt-cmdr/ras-commander-fast-mesh) | MIT | `fast-mesh`, `full` and `all` extras |
| [`ras-commander-fast-preprocess`](https://github.com/gpt-cmdr/ras-commander-fast-preprocess), [`ras-commander-fast-unsteady`](https://github.com/gpt-cmdr/ras-commander-fast-unsteady) | MIT | Not installed by any extra. Experimental research engines, not for regulatory use, and not HEC software. |

`ras-commander-fast-map` combines code under several permissive licenses; its
repository lists the notices for each component.

## Adapted code and design influences

| Project | License | Relationship |
|---|---|---|
| [`rashdf`](https://github.com/fema-ffrd/rashdf) (FEMA Future of Flood Risk Data) | MIT | HDF functions adapted and extended in `ras_commander.hdf`; the MIT notice is retained in the affected source files. |
| [`pyHMT2D`](https://github.com/psu-efd/pyHMT2D) (Xiaofeng Liu) | MIT | HEC-RAS 2D HDF handling methods adapted into the HDF interfaces. |
| [`rivia`](https://github.com/gyanz/rivia) (Gyan Basyal; WEST Consultants, Inc.) | Apache-2.0 | Source of the StoreAllMaps approach in `RasProcess` and the conceptual basis for `HdfResultsQuery`. |
| [`pydsstools`](https://github.com/gyanz/pydsstools) (Gyan Basyal) | MIT | Design influence on `RasDss`; optional dependency of the `dss-native` extra. |
| [`dssrip2`](https://github.com/mkoohafkan/dssrip2) (Michael Koohafkan) | MIT | HEC Monolith download and management approach replicated in `_hec_monolith.py`. |
| [`funkshuns`](https://pypi.org/project/funkshuns/) (Sean Micek) | No license file in the PyPI release; used with explicit author permission | `unByte` adapted as `RasUtils.decode_byte_strings`. |
| ras2fim-2D (Andy Carter, The University of Texas at Austin) | BSD-3-Clause | Sample preparation and mapping logic adapted in `ras_commander.fim`; see [`ras_commander/fim/THIRD_PARTY_NOTICES.md`](https://github.com/gpt-cmdr/ras-commander/blob/main/ras_commander/fim/THIRD_PARTY_NOTICES.md). |

The full license texts are reproduced in
[`THIRD_PARTY_NOTICES.md`](https://github.com/gpt-cmdr/ras-commander/blob/main/THIRD_PARTY_NOTICES.md).
The README's
[Acknowledgments](https://github.com/gpt-cmdr/ras-commander#acknowledgments)
section describes these contributions in more detail.

## HEC-RAS

HEC-RAS, HEC-DSS, RASMapper, and their libraries are software of the U.S. Army
Corps of Engineers Hydrologic Engineering Center. RAS Commander does not
redistribute them. Features that run HEC-RAS require a separately installed
HEC-RAS or one of the documented container images.
