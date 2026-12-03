---
title: Validating, approving and reporting gaps for fast-mesh
description: Qualify the experimental fast-mesh engine on your own HEC-RAS project, save an approval so engine="auto" can use it, and report any gap without sharing project data.
---

# Validating, approving and reporting gaps for fast-mesh

fast-mesh is an experimental Rust mesh engine. It is independent of HEC, and it is not
official HEC software. HEC-RAS stays RAS Commander's default mesh engine. This page
shows how to prove, on your own project, that fast-mesh reproduces HEC-RAS 7.0.1's
mesh. It also covers saving an approval so that `engine="auto"` uses fast-mesh, and
reporting a gap when the engines differ. The engine itself is described in
[Experimental mesh engine](../native-engine.md#mesh-engine).

## Prerequisites

- Windows with HEC-RAS 7.0.1 installed. RAS Commander runs HEC-RAS geometry
  preprocessing on a staged copy for the reference. Accepting HEC's Terms and
  Conditions for Use is a separate step that this procedure does not do.
- The fast-mesh executable:
  - `pip install "ras-commander[fast-mesh]"` (or `pip install ras-commander-fast-mesh`) on
    Windows x64 and Linux x86_64;
  - or set `RAS_COMMANDER_FAST_MESH_EXE` to a locally built executable.
  `GeomMeshEngine.is_fast_mesh_available()` checks either.
- A plan that uses the geometry, because native preprocessing runs through a plan.
- Free disk space for two copies of the project, and a short workspace path, because
  HEC-RAS needs short paths.

## 1. Validate

```python
from ras_commander import RasEngineQualification

report = RasEngineQualification.validate_mesh(
    r"D:\models\Muncie",          # project folder, .prj or RasPrj
    "02",                         # geometry number or .g## path
    profile="hec701-exact",       # the only qualifiable profile
    seeds="stored",               # or "generated"
    repair=False,
    workspace=r"D:\rasq",         # staged copies and reports go here
)
print(report.status)              # equivalent, not_equivalent, fast_mesh_failed, comparison_failed, ...
print(report.summary())
print(report.tables)              # one row per area and mesh table
```

The source project is only read. `validate_mesh` does the following:
- it fingerprints the source tree before and after the run;
- it builds the HEC-RAS 7.0.1 mesh on one staged copy through
  `GeomPreprocessor.run_geometry_preprocessor`;
- it runs fast-mesh into another copy;
- it compares the 15 mesh tables of every 2D area. A table matches only with the same
  shape, the same dtype and the same bytes;
- it checks the fast-mesh run manifest.

It writes the full report to `qualification_report.json` in the workspace. The
staged copies are deleted afterward unless `keep_projects=True`.

![Native HEC-RAS 7.0.1 vs fast-mesh 0.1.0 side-by-side byte-for-byte verification on Muncie g02](../assets/fast-mesh/fast-mesh-native-vs-fastmesh-muncie.png)

*Example `validate_mesh` equivalence outcome on the public HEC example project `Muncie` (`g02`, 5,391 real cells), with a 76-cell breakline-junction zoom showing face-for-face identity: all 15 geometry HDF mesh tables produced by `ras-commander-fast-mesh 0.1.0` match native HEC-RAS 7.0.1 byte for byte with identical SHA-256 digests.*

| `status` | Meaning | Next step |
|---|---|---|
| `equivalent` | Every table is identical, every check passed, and the source is unchanged | [Approve](#2-approve) |
| `not_equivalent` | At least one table or manifest check differs | [Report the gap](#3-report-a-gap) |
| `fast_mesh_failed` | fast-mesh refused the input or failed; `report.checks["fast_mesh_run"]["code"]` holds its error code | Report the gap |
| `comparison_failed` | An output could not be compared, for example an unreadable geometry HDF; the staged copies are still cleaned up and the source is still checked | Report the gap |
| `engine_changed` | The fast-mesh executable changed between the start of validation and the candidate build, so the result is credited to neither build | Keep one engine installed and validate again |
| `native_reference_failed` | HEC-RAS preprocessing failed, so fast-mesh was not judged | Fix the model in HEC-RAS first; this is not a fast-mesh gap |
| `reference_not_qualifying` | The reference was built with a HEC-RAS version other than 7.0.1, which `hec701-exact` requires | Re-run with HEC-RAS 7.0.1 |

## 2. Approve

```python
status = report.approve(note="Validated on the 2026 existing-conditions geometry")
```

`approve()` refuses unless the report is `equivalent`, and unless the inputs and the
installed engine still match the report. It writes one file,
`<project>/.ras-commander/engine_approvals.json`, which records:
- the engine, version and commit, profile, `repair` and `seeds`;
- the SHA-256 of the geometry text, the source geometry HDF and the `.prj`;
- the HEC-RAS reference version and method;
- the date, user and ras-commander version, and the report summary.

Then:

```python
from ras_commander import GeomMeshEngine

GeomMeshEngine.resolve_mesh_engine("02", project=r"D:\models\Muncie")
# {'engine': 'fast-mesh', 'reason': 'valid approval (...)'}
GeomMeshEngine.build_mesh("02", r"D:\work\Muncie_meshed", engine="auto",
                          project=r"D:\models\Muncie")
```

An approval applies only to the project file (`.prj`), geometry, profile, `repair` and
`seeds` it was made for. In a folder that holds several projects, pass the `.prj` (or a
`RasPrj`); `auto` never uses an approval made for another project in the same folder.
`areas=` is accepted only by an explicit `engine="fast-mesh"` run, because approvals
cover the whole geometry. Several changes make it invalid, and `auto` then runs HEC-RAS again:
- editing the geometry text;
- rewriting the geometry HDF, including running HEC-RAS preprocessing in the source
  project;
- changing the `.prj`;
- installing another fast-mesh version or build (the executable's SHA-256 is recorded).

Manage approvals with these helpers:

```python
RasEngineQualification.status(r"D:\models\Muncie", engine="fast-mesh", scope="02")
RasEngineQualification.list_approvals(r"D:\models\Muncie")   # valid and reasons columns
RasEngineQualification.revoke(r"D:\models\Muncie", engine="fast-mesh", scope="02")
```

## 3. Report a gap

When the result is not equivalent, `validate_mesh` writes `fast-mesh-gap-report.md`
and `fast-mesh-gap-report.json` under `<workspace>/.../gap-report/`
(`report.gap_report`). You can also write one yourself:

```python
paths = RasEngineQualification.write_gap_report(report, r"D:\rasq\gap")
```

The bundle lists:
- the engine, version, commit, profile, `repair` and `seeds`;
- the HEC-RAS reference;
- the mismatching tables, with counts and the first differing row index;
- the manifest validation codes;
- reproduction guidance;
- a pre-filled GitHub issue title and body, and guidance for preparing a pull request.

By default it contains no project data: area names become `area-1`, `area-2`, ...,
and it holds no coordinates, values, paths, project names or user names. Pass
`include_project_data=True` only if you are allowed to share those details, and
review the bundle before sharing it. Nothing is ever posted for you.

To contribute:

1. Open an issue at
   [gpt-cmdr/ras-commander-fast-mesh](https://github.com/gpt-cmdr/ras-commander-fast-mesh/issues)
   with the pre-filled text (wrapper issues belong in
   [gpt-cmdr/ras-commander](https://github.com/gpt-cmdr/ras-commander/issues)).
2. Better still, reproduce the gap on a public `RasExamples` project, or cut it down to
   one area with synthetic coordinates, and attach that instead of private model files.
3. If you can fix it, prepare a pull request with a failing conformance case built
   from public or synthetic data. A gap in RAS Commander's wrapper, rather than in the
   engine, belongs in a pull request to `gpt-cmdr/ras-commander`.

Every reported gap, and every project that validates cleanly, widens the inputs on
which the engine's equivalence is demonstrated.

![fast-mesh 0.1.0 qualification summary and documented residuals](../assets/fast-mesh/fast-mesh-qualification-summary.png)

*Published `ras-commander-fast-mesh 0.1.0` qualification baseline, including the two corpus areas below 15/15 and the Windows-vs-Linux difference on generated-seed `--repair` runs (`netpow32.exe` runs on Windows only).*
