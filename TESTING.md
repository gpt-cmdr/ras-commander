# Testing ras-commander

This guide is for reviewers and contributors. It explains which tests run
without HEC-RAS, which tests need HEC-RAS or other external resources, and how
to run each group.

The test suite lives in `tests/` (775 `test_*.py` modules). The 147 example
notebooks in `examples/` are a separate set of executed workflows; they use
official HEC-RAS example projects and are not collected by pytest.

## Quick start: the offline tier

The offline tier needs no HEC-RAS installation, no secrets, and no remote
workers. Run the commands below on Windows with Python 3.12 to reproduce
[`tests-offline.yml`](.github/workflows/tests-offline.yml). That workflow uses
a CLB self-hosted Windows runner. The Linux CI workflows cover selected
portable tests. The full offline tier includes Windows-specific qualification
and path behavior.

```bash
python -m pip install -e ".[full,precip,usgs,remote-all,gui]" setuptools h5netcdf nbconvert "pytest>=8,<9" pytest-xdist
python -B -m pytest tests \
  -m "not integration and not real_ras and not transport and not slow and not network" \
  --ignore=tests/rust_first_tier_exports \
  --deselect tests/test_owned_process_scope.py \
  --deselect tests/test_rust_preprocess_review_fixes.py \
  -p no:cacheprovider -n auto -q -rfE
python -B -m pytest \
  tests/test_owned_process_scope.py tests/test_rust_preprocess_review_fixes.py \
  -m "not integration and not real_ras and not transport and not slow and not network" \
  -p no:cacheprovider -p no:xdist -q -rfE
```

- The workflow also passes `--deselect` for eleven tests that do not yet carry
  an opt-in marker: nine load RASMapper libraries from an installed HEC-RAS
  (they pass on a machine with HEC-RAS installed), and two exercise the live
  qualification supervisor's parent/child authorization handshake. The
  workflow file lists them.
- The install omits the `mesh` (pythonnet) and `dss` (pyjnius) extras. The
  RASMapper .NET interop needs an installed HEC-RAS and the Java DSS backend
  needs a JVM, so tests for those paths skip in this tier.
- pytest is held below version 9 because several tests compare sequences of
  coordinate tuples with `pytest.approx`, which pytest 9 rejects.
- `-n auto` runs the tests in parallel with `pytest-xdist`; omit it to run
  serially.
- Two load-sensitive modules run in a separate serial command, both here and
  in the workflow, so they keep full coverage without parallel load:
  `tests/test_owned_process_scope.py` starts real process trees and scans
  host-wide interpreter processes, which other xdist workers also create and
  stop, and `tests/test_rust_preprocess_review_fixes.py` includes a test with a
  real 0.4-second wall-clock deadline that a contended runner can miss. The
  parallel command deselects them and the second command runs them with
  `-p no:xdist`.
- Some offline tests download public HEC-RAS example projects through
  `RasExamples` on first use, so the first run needs internet access. Each
  pytest worker extracts projects under its own temporary directory, not the
  current directory.
- `-B` and `-p no:cacheprovider` keep `__pycache__` and `.pytest_cache` out of
  the working tree.

## Test tiers and pytest markers

Markers are declared in [`pyproject.toml`](pyproject.toml). The offline tier
excludes the first five markers below. The remaining markers describe tests
that run in the offline tier.

| Marker | Meaning | In offline tier |
|---|---|---|
| `integration` | Opt-in real-project or external-dependency smoke tests | No |
| `real_ras` | Opt-in real HEC-RAS execution through an isolated qualification worker | No |
| `transport` | Remote, container, WSL, Wine, or worker transport qualification | No |
| `slow` | Long-duration qualification tests | No |
| `network` | Reads public internet endpoints; skipped when the endpoint is unreachable | No |
| `qualification_critical` | Real-project classification qualification gates (usually also `integration`) | Only when not also excluded |
| `qualification_harness` | Deterministic qualification infrastructure; does not execute HEC-RAS | Yes |
| `offline_evidence` | Inspects existing artifacts without HEC-RAS execution or COM | Yes |
| `destructive_copy` | Mutates only a disposable staged project copy | Yes |
| `cross_version` | Plan declaration and selected HEC-RAS engine intentionally differ | Yes |
| `failure_injection` | Controlled failure or interruption boundary | Yes |
| `packaged_catalog` | Reads the packaged container image catalog | Yes |
| `synthetic_hdf_layout` | Writes an HDF layout HEC-RAS does not produce; skipped when `RAS_COMMANDER_FAST_HDF` requires the native engine | Yes |

Offline tests that use Windows-only, HEC-RAS, Java, or .NET RASMapper
features are written to skip when the prerequisite is missing, so skipped
tests are expected on a machine without HEC-RAS. If an offline test fails only
because such a prerequisite is absent, please report it as a bug.

## Tiers that need HEC-RAS or other resources

These tiers are opt-in. Besides the marker, most of these tests also require an
environment variable, such as `RAS_COMMANDER_RUN_HECRAS_INTEGRATION=1` or
`RUN_RAS_PRECIP_QUALIFICATION=1`, and skip with a message that names the
variable when it is not set. Each test module's docstring documents its
variables and prerequisites.

| Tier | Requirements | Example command |
|---|---|---|
| Integration | Windows, an installed HEC-RAS version, and public example projects | `python -m pytest tests -m integration` |
| Real HEC-RAS execution | Windows with HEC-RAS 6.x or 7.x installed and its terms accepted | `python -m pytest tests -m real_ras` |
| Transport | Docker, WSL, Wine, Slurm/Apptainer, or a remote worker, depending on the test | `python -m pytest tests -m transport` |
| Network | Internet access to public services (USGS, NOAA, FEMA) | `python -m pytest tests -m network` |
| Slow | Time; most also need HEC-RAS | `python -m pytest tests -m slow` |

Targeted workflows in `.github/workflows/` (stored HDF, native HDF, native
DSS, optional FIM, text API contract, plugin contracts) run selected tests on
self-hosted runners that have HEC-RAS installed. Pull requests from forks skip those self-hosted jobs, and a
maintainer reruns them from a branch in this repository. The offline and JOSS
draft PDF workflows use the same fork guard.

## Native engine checks

- `tests/rust_first_tier_exports/` needs a Cargo-built harness and a local
  fixture root (`RAS_EXPORT_FIXTURE_ROOT`). Its
  [README](tests/rust_first_tier_exports/README.md) gives the build steps.
  The offline tier skips this directory with `--ignore`.
- Set `RAS_COMMANDER_FAST_HDF=h5py` to run the suite with the h5py reference
  implementation instead of the native HDF engine, or
  `RAS_COMMANDER_FAST_HDF=required` to fail instead of falling back.

## JOSS manuscript and figure

Run these checks from the repository root in an environment with PyYAML and
Matplotlib installed. They do not require HEC-RAS or network access.

```bash
export PYTHONDONTWRITEBYTECODE=1
python -I -B paper/validate_paper.py
python -I -B paper/architecture.py --check
```

The manuscript validator checks JOSS metadata, citation keys, DOI or URL
fields, local figure and example notebook targets, and named package
interfaces. Verify any new bibliography DOI or URL against its live source.
The draft PDF workflow runs both checks, builds with Open Journals Inara,
and uploads the rendered PDF.

The JOSS paper figure is generated by `paper/architecture.py`, which describes
the figure as data and draws it from that description. In any environment with
Matplotlib, `python -I -B paper/architecture.py --check` verifies that the
committed `paper/architecture.png` is a valid, non-empty PNG of the expected
size (3000 x 2280 pixels) and that the SHA-256 of the figure description stored
in its metadata matches the script, so a figure that was not re-rendered after
a change to the script fails. The check does not depend on the operating system
or Matplotlib version, and the draft-PDF workflow runs it.

`python -I -B paper/architecture.py --check-strict` also re-renders the figure and
compares bytes. Font rasterization differs between operating systems, FreeType
builds, and Matplotlib releases, so the strict check passes only in the
environment that produced the figure. That environment is stored in the PNG's
`Environment` metadata and printed by both checks; the committed figure was
rendered with Python 3.14.3, Matplotlib 3.10.8, and FreeType 2.6.1 on
Windows 11.
