---
title: fast-unsteady v0.7.0 Benchmarks
description: Run times for fast-unsteady v0.7.0 and HEC-RAS 7.0.2 on CPU and GPU, the cost of a 100-storm ensemble, and explicit GPU solver throughput, with methods and limits.
social_image: assets/ras-commander-fast-unsteady_social.png
social_image_alt: "RAS Commander Fast-Unsteady: Experimental Rust Unsteady-Flow Engine (Opt-In)"
---
# fast-unsteady v0.7.0 benchmarks

These benchmarks compare [`fast-unsteady`](native-unsteady-engine.md) v0.7.0 with Linux
HEC-RAS 7.0.2. They measure speed. Results do not match HEC-RAS on every plan, so read them with the
[known differences](native-unsteady-engine.md#unsteady-known-differences).

!!! warning "Experimental · Not for Regulatory Use"
    `fast-unsteady` is an independent research solver with no HEC or USACE endorsement.

## Single plans {#single-plans}

Times are for the whole run in seconds, including startup and output. HEC-RAS and the CPU solver used
eight cores. Parentheses show speed relative to HEC-RAS, where values below 1× are slower.
DW is diffusion wave and SWE is shallow water.

**Larger meshes tended to gain more from a GPU**, though results also varied by plan and
equation set. In these tests, GPUs were slower than HEC-RAS or
only modestly faster on most models below about 50,000 cells. From about 138,000 cells up, they were
4.8 to 17 times faster on the plans that met the stage tolerance.

| Plan | Cells | HEC-RAS | CPU | A10 | A100 |
|---|---:|---:|---:|---:|---:|
| Chippewa SWE | 354 | 0.5 | 0.4 (1.5×) | 2.5 (0.2×) | — |
| BaldEagle p19 DW | 3,439 | 12.5 | 14.8 (0.8×) | 31.6 (0.4×) | — |
| Muncie DW | 7,257 | 7.5 | 2.6 (2.9×) | 5.2 (1.4×) | — |
| Muncie SWE | 7,257 | 7.7 | 3.0 (2.6×) | 9.3 (0.8×) | — |
| BaldEagle p06 DW | 18,066 | 155.0 | 122.3 (1.3×) | 160.7 (1.0×) | 143.7 (1.1×) |
| Tuolumne DW | 25,462 | 15.2 | 6.9 (2.2×) | 10.0 (1.5×) | — |
| Tuolumne SWE | 25,462 | 76.2 | 35.3 (2.2×) | 47.5 (1.6×) | — |
| Kalamazoo DW | 48,124 | 90.3 | 45.3 (2.0×) | 68.7 (1.3×) | — |
| Kalamazoo SWE | 48,124 | 346.2 | 218.1 (1.6×) | 118.4 (2.9×) | 80.8 (4.3×) |
| BaldEagle p01 SWE, 1 h | 87,039 | 26.9 | 12.3 (2.2×) | 16.1 (1.7×) | — |
| BaldEagle p01 SWE, 72 h | 87,039 | 2,602.9 | 1,283.3 (2.0×) † | — | — |
| WA2 DW | 138,005 | 93.0 | 73.3 (1.3×) | 17.2 (5.4×) | — |
| WA2 SWE | 138,005 | 41.6 | 14.9 (2.8×) | 7.1 (5.8×) | — |
| UPGU3 DW | 292,677 | 29.1 | 11.7 (2.5×) † | 4.6 (6.4×) † | 4.7 (6.2×) † |
| UPGU3 SWE | 292,677 | 437.2 | 195.0 (2.2×) | 90.3 (4.8×) | 67.0 (6.5×) |
| MIDG02 DW | 507,853 | 601.4 | 322.7 (1.9×) † | 106.8 (5.6×) † | 85.9 (7.0×) † |
| MIDG02 SWE | 507,853 | 398.1 | 147.3 (2.7×) | 50.9 (7.8×) | 36.0 (11.1×) |
| Galveston SWE | 533,639 | 157.7 | 42.9 (3.7×) | 16.1 (9.8×) | 12.3 (12.8×) |
| EastGalvBay DW | 1,133,288 | 165.8 | 19.0 (8.7×) | 11.8 (14.1×) | 9.6 (17.2×) |
| EastGalvBay SWE | 1,133,288 | 502.5 | 160.4 (3.1×) | 46.0 (10.9×) | 33.3 (15.1×) |
| Cummins DW | 1,511,766 | 111.0 | 35.6 (3.1×) | 14.8 (7.5×) | 15.4 (7.2×) |
| Cummins SWE | 1,511,766 | 591.3 | 181.8 (3.3×) | 60.5 (9.8×) | 44.1 (13.4×) |
| Guadalupe DW, original | 5,365,818 | 500.9 | 147.7 (3.4×) | 59.8 (8.4×) | 66.3 (7.6×) |
| Guadalupe DW, 152 outlets open | 5,365,818 | 884.9 | 149.5 (5.9×) | 63.6 (13.9×) † | 64.5 (13.7×) † |

† Cell water levels differed from HEC-RAS by more than the tolerance. A dash means not run.
Meeting the stage tolerance does not show that flows or other outputs match.

[![Speed relative to HEC-RAS by mesh size, and startup and stepping time for six plans](assets/fast-unsteady/v070-pareto-single-plan-scaling.svg)](assets/fast-unsteady/v070-pareto-single-plan-scaling.svg)

**Startup can dominate.** HEC-RAS spent 329 of its 346 seconds on Kalamazoo SWE in
initialization, which includes a 6-hour ramp-up before a 30-minute event. Comparing only the
time-stepping loop would miss most of the run.

## 100-storm ensemble {#ensemble}

An A10 GPU ran 100 MIDG02 diffusion-wave storms of 30 hours each in 7.46 hours of GPU time, at an estimated
cost of $9.62. The HEC-RAS and A100 rows are projections from smaller samples.

| Platform | Basis | Hours per 100 storms | Cost per 100 storms | Speed vs. HEC-RAS | Cost vs. HEC-RAS |
|---|---|---:|---:|---:|---:|
| HEC-RAS, 8 CPU cores | Projected from 4 storms | 90.5 | $33.29 | — | — |
| A10 | Measured, 100 storms | 7.46 | $9.62 | 12.1× faster | 3.5× lower |
| A100 | Projected from 10 storms | 3.14 | $6.25 | 28.8× faster | 5.3× lower |

[![Cost and run time for 100 storms, with the time for each batch of ten](assets/fast-unsteady/v070-pareto-ensemble-cost-throughput.svg)](assets/fast-unsteady/v070-pareto-ensemble-cost-throughput.svg)

- Storms ran in batches of ten on one GPU, each with its own roughness, curve numbers and rainfall.
- Hours are the sum of batch run times. Costs use list prices of $0.368 per hour for the CPU machine,
  $1.29 for the A10 and $1.99 for the A100, and exclude setup, idle time and storage.
- The storms were not individually compared with HEC-RAS. In the single-plan GPU tests above,
  MIDG02 diffusion wave exceeded the stage tolerance.
- **Outputs differed.** The GPU runs wrote compact HDF results (`fim-slim`) and no DSS. HEC-RAS wrote its
  full results and DSS, so part of the time difference comes from writing less output.

## Explicit GPU solver {#explicit-lts}

The [explicit solver](native-unsteady-engine.md#explicit-lts) uses the equations of a HEC-RAS
2025 development release. These runs measure throughput only. Their hydraulic accuracy has not been
checked, and no timing comparison with HEC-RAS 2025 has been made.

| Plan, dry start | Cells | A10 (s) | A100 (s) | A100 speed vs. real time |
|---|---:|---:|---:|---:|
| Tuolumne | 25,462 | 91.69 | 80.19 | 1,077× |
| Kalamazoo | 48,124 | 7.52 | 7.22 | 249× |
| MIDG02, rain | 507,853 | 189.16 | 85.83 | 25.2× |
| MIDG02, inflow only | 507,853 | 16.53 | 13.35 | 162× |
| Galveston | 533,639 | 43.45 | 21.25 | 16.9× |
| Cummins | 1,511,766 | 44.69 | 25.64 | 23.4× |
| Guadalupe, 10 separate areas | 5,365,818 | 55.66 | 56.77 | 21.1× |

[![Explicit solver throughput on A10 and A100 GPUs, and A100 speed relative to real time](assets/fast-unsteady/v070-pareto-explicit-lts-ladder.svg)](assets/fast-unsteady/v070-pareto-explicit-lts-ladder.svg)

- **Do not compare these times with the HEC-RAS 7.0.2 times above.** The explicit runs have no
  infiltration, so the rain cases carried several times more water: 5.0 times the HEC-RAS
  rainfall excess on Cummins and 2.7 times on MIDG02.
- Some rain was also missed as the storm began on dry ground: 0.33% on Cummins and 0.09% on MIDG02.
- Starting conditions and inputs differ from the single-plan tests. Kalamazoo skipped the ramp-up,
  Galveston started dry, and Guadalupe ran as ten independent areas with different inflows.
- Cell-steps per second in the figure count every mesh cell, wet or dry, at each global step.
- Results were bit-for-bit identical in all 16 CPU–GPU pairs and all 11 A10–A100 pairs. This shows
  the solver is reproducible, not that it is accurate.

## Models {#models}

| Model | Source |
|---|---|
| BaldEagle, Chippewa | USACE HEC-RAS 6.x example projects |
| Muncie, Tuolumne | USACE HEC-RAS example projects |
| Kalamazoo | USGS, [doi:10.5066/P13CPA5B](https://doi.org/10.5066/P13CPA5B) |
| WA2 | FEMA Region 6 eBFE, Amite |
| UPGU3 | FEMA Region 6 eBFE, Upper Guadalupe |
| MIDG02 | FEMA Region 6 eBFE, Middle Guadalupe |
| Galveston, EastGalvBay | FEMA Region 6 eBFE, West and East Galveston Bay |
| Guadalupe | Ten FEMA Region 6 eBFE Upper and Middle Guadalupe models merged into one input |
| Cummins | CLB Engineering model built from public data, [doi:10.5281/zenodo.25829787](https://doi.org/10.5281/zenodo.25829787) |

## Methods and data {#methods}

CPU runs used OCI E5.Flex machines. GPU runs used Lambda A10 and A100 SXM4 machines. Each machine
ran one solve or batch at a time. HEC-RAS and CPU times are means of repeated runs where available.
Most GPU cases ran once, so small differences are not meaningful.

The [benchmark data and protocol](https://github.com/gpt-cmdr/floodproofs/tree/475c7cb88d95f0af3c3d5818ae155b05cb5a842e/papers/multi_storm_ensemble_batched_engine/data) are public. To rebuild the figures, download that directory and run
`python scripts/generate_fast_unsteady_v070_figures.py DATA` from a RAS Commander checkout. This also
writes the [summary JSON](assets/fast-unsteady/v070-pareto.json). It does not rerun the simulations.

## Earlier thread-scaling test {#unsteady-thread-scaling}

??? info "Small-mesh workstation results · 0.1.1-exp only"
    This earlier test compared whole-process `fast-unsteady` time with the unsteady
    computation time recorded by HEC-RAS, which excludes startup and post-processing.
    It used a different release, solver policy and timing basis from the cloud study.

    ![Historical small-mesh thread scaling, speedup, efficiency and peak memory](assets/fast-unsteady/fast-unsteady-thread-scaling.png)

    See the [historical protocol](https://github.com/gpt-cmdr/ras-commander-fast-unsteady/blob/e6fd5c8aa7b6b4181ac049bff0941779f5e54db2/docs/benchmarks/2026-12-04-thread-scaling.md)
    and [underlying measurements](assets/fast-unsteady/fast-unsteady-thread-scaling.json).
