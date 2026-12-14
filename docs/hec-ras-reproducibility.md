# Reproduce an HEC-RAS unsteady solve

Pin the HEC-RAS release, operating system, frozen solver inputs, reproducibility mode, and effective core counts when building a numerical reference. Four HEC-RAS 7.0.2 example cases repeated bitwise at fixed settings. In the BaldEagleCrkMulti2D bridges-only case, all three eight-core Linux repeat pairs differed. Changing the core count or operating system produced differences on some plans, with the largest water surface elevation differences in the Chippewa SWE-ELM case.

The solver receives a compiled mesh. Verify the geometry used by each run before attributing differences to the solver. [Reproduce a 2D mesh across runs](mesh-reproducibility.md)

## Computation Reproducibility Mode

In the HEC-RAS Unsteady Flow Analysis editor, open **Options → Computation Options and Tolerances → General** and select the reproducibility option. The table shows the corresponding `Computation Reproducibility Mode` values in plan files. [HEC-RAS 7.0 2D User's Manual: Numerical Reproducibility](https://www.hec.usace.army.mil/confluence/rasdocs/r2dum/7.0/running-a-model-with-2d-flow-areas/numerical-reproducibility)

| Value | HEC option | Documented behavior |
| ---: | --- | --- |
| 0 | Hydraulics Accurate | Default. Permits the most parallel computation. |
| 1 | More Reproducible | Runs global statistics calculations and the PARDISO matrix solve serially where applicable. |
| 2 | Most Reproducible | Serializes additional calculations and enables Intel oneMKL Conditional Numerical Reproducibility. |

Modes 1 and 2 produced the same result bits as mode 0 at fixed platform and effective cores for Muncie, BaldEagleCrkMulti2D p17 and p19, and Chippewa. The bridges-only case showed eight-core Linux variation even with mode held fixed. The Linux 7.0.2 engine reported single-threaded PARDISO for modes 1 and 2 where that solve was used and reported enabling Conditional Numerical Reproducibility in mode 2. The records still showed the requested routing core counts. Record both the mode and effective cores when reproducing a run.

## Observed spread in HEC example projects

The study used the public HEC example projects cataloged by `RasExamples`. The descriptions identify the selected plans and their study variants. Each case used frozen geometry and matching output times. We compared the Windows and vendor Linux builds of HEC-RAS 7.0.2 at the same version and held the host fixed within each platform and case. [HEC-RAS example projects download](https://www.hec.usace.army.mil/software/hec-ras/download.aspx)

Each case has 20 solves and 32 pairs. The pairs include 12 mode-0 repeats, eight contrasts between mode 0 and mode 1 or 2 at fixed core count, and 12 contrasts across core counts or operating systems. All repeat and fixed-core mode pairs met L1 in Muncie, p17, p19, and Chippewa. The bridges-only results are reported separately below. These verdicts describe agreement between the two native runs in each pair.

WSE is the maximum absolute water surface elevation difference across the compared time series. Relative discharge is the largest value of peak absolute difference divided by peak absolute baseline discharge, calculated separately for each discharge dataset. The baseline is one core for core-count comparisons and Windows for platform comparisons. Cumulative volume is reported separately from discharge. The table maxima can occur at different locations or times.

### Muncie, p03 breach-disabled Diffusion Wave

This Diffusion Wave study variant derives from the HEC **Unsteady Run with 2D 50ft Grid** plan. The study disabled the levee breach and enabled detailed computation logging (`Write Detailed`). The source core setting resolved to eight 1D cores and four cores per 2D flow area.

| Contrast | Pairs | Max WSE (ft) | Max relative discharge | Result |
| --- | ---: | ---: | ---: | --- |
| Windows, one core vs. source cores | 3 | 0 | 0% | Meets L2 (results bitwise; core-count attribute differs) |
| Linux, one core vs. source cores | 3 | 0 | 0% | Meets L2 (results bitwise; core-count attribute differs) |
| Windows vs. Linux, one core | 3 | 0 | 0% | Meets L1 |
| Windows vs. Linux, source cores | 3 | 0 | 0% | Meets L1 |

All 172 compared result datasets matched bitwise. The core-count contrasts changed a core-count summary attribute.

### BaldEagleCrkMulti2D, p19

This study variant derives from the HEC **SA to 2D Dam Break Run** plan. The study enabled detailed computation logging (`Write Detailed`) for the active dam breach case. The source core setting resolved to eight 1D cores and eight per 2D flow area.

| Contrast | Pairs | Max WSE (ft) | Max relative discharge | Result |
| --- | ---: | ---: | ---: | --- |
| Windows, one vs. eight cores | 3 | 0 | 0.000006871% | Meets L2 |
| Linux, one vs. eight cores | 3 | 0.00006104 | 0.000006871% | Meets L2 |
| Windows vs. Linux, one core | 3 | 0 | 0.000006871% | Meets L2 |
| Windows vs. Linux, eight cores | 3 | 0.00006104 | 0.000006871% | Meets L2 |

### BaldEagleCrkMulti2D, p17

This study variant derives from the HEC **2D to 1D No Dam** coupled-flow plan. Preparation upgraded its geometry HDF to 7.0.2 and froze it for the study. The study enabled detailed computation logging (`Write Detailed`). The source core setting resolved to eight 1D cores and eight per 2D flow area.

| Contrast | Pairs | Max WSE (ft) | Max relative discharge | Result |
| --- | ---: | ---: | ---: | --- |
| Windows, one vs. eight cores | 3 | 0.009766 | 0.216520% | Fails L2 on discharge and volume accounting |
| Linux, one vs. eight cores | 3 | 0.012573 | 0.316829% | Fails L2 on WSE and discharge |
| Windows vs. Linux, one core | 3 | 0.008667 | 0.180074% | Fails L2 on discharge and volume accounting |
| Windows vs. Linux, eight cores | 3 | 0.012268 | 0.312351% | Fails L2 on WSE and discharge |

All 12 core-count and platform pairs exceeded 0.1% relative discharge. Six also exceeded 0.01 ft WSE.

### Chippewa_2D, p02 SWE-ELM

The study variant uses the HEC **100ft Sediment** plan with sediment transport disabled and the 2D flow area set to **SWE-ELM**. The source core setting resolved to eight 1D cores and eight per 2D flow area.

| Contrast | Pairs | Max WSE (ft) | Max relative discharge | Result |
| --- | ---: | ---: | ---: | --- |
| Windows, one vs. eight cores | 3 | 0.135925 | 0.013385% | Fails L2 on WSE |
| Linux, one vs. eight cores | 3 | 0.162720 | 0.010428% | Fails L2 on WSE and volume accounting |
| Windows vs. Linux, one core | 3 | 0.143127 | 0.013357% | Fails L2 on WSE |
| Windows vs. Linux, eight cores | 3 | 0.157959 | 0.009866% | Fails L2 on WSE and volume accounting |

SWE-ELM transports momentum using an Eulerian-Lagrangian advection calculation. When flow is near the wetting or drying threshold, small arithmetic differences can change which cells participate in subsequent computations. The Chippewa differences concentrated around wetting and drying, and the compared meshes matched. The observation identifies where differences persisted. The study did not isolate the first arithmetic operation that differed. [HEC-RAS 7.0 2D User's Manual: Computation Options and Tolerances](https://www.hec.usace.army.mil/confluence/rasdocs/r2dum/7.0/running-a-model-with-2d-flow-areas/2d-computation-options-and-tolerances)

All 12 core-count and platform pairs also had wet/dry differences at some cell-times with WSE differences above 0.01 ft.

### BaldEagleCrkMulti2D, p05 bridges-only Diffusion Wave

This study variant derives from **Single 2D area with Bridges FEQ**. It retains seven bridge openings and uses Diffusion Wave.

| Mode-0 repeat setup | Pairs | Differing datasets per pair | Max WSE (ft) | Max relative discharge | Result |
| --- | ---: | ---: | ---: | ---: | --- |
| Windows, one core | 3 | 0/216 | 0 | 0% | Meets L1 |
| Windows, eight cores | 3 | 0/216 | 0 | 0% | Meets L1 |
| Linux, one core | 3 | 0/216 | 0 | 0% | Meets L1 |
| Linux, eight cores | 3 | 81–83/216 | 0.00018311 | 0.00000812% | Fails L1, meets L2 |

Windows repeated bitwise at both core counts. On Linux, all three one-core repeat pairs matched bitwise. At eight cores, all three Linux repeat pairs differed at identical settings and met the L2 limits of 0.01 ft WSE and 0.1% relative discharge.

| Mode contrast at fixed cores | Pairs | Differing datasets per pair | Max WSE (ft) | Max relative discharge | Result |
| --- | ---: | ---: | ---: | ---: | --- |
| Windows, mode 0 vs. 1 or 2, one core | 2 | 0/216 | 0 | 0% | Meets L1 |
| Windows, mode 0 vs. 1 or 2, eight cores | 2 | 0/216 | 0 | 0% | Meets L1 |
| Linux, mode 0 vs. 1, one core | 1 | 0/216 | 0 | 0% | Meets L1 |
| Linux, mode 0 vs. 2, one core | 1 | 0/216 | 0 | 0% | Meets L1 |
| Linux, mode 0 vs. 1, eight cores | 1 | 83/216 | 0.00067139 | 0.00001320% | Fails L1, meets L2 |
| Linux, mode 0 vs. 2, eight cores | 1 | 81/216 | 0.00006104 | 0.00000812% | Fails L1, meets L2 |

The eight-core Linux mode-0 repeats already varied, so the mode pairs cannot isolate a mode effect.

| Core-count or platform contrast | Pairs | Max WSE (ft) | Max relative discharge | Result |
| --- | ---: | ---: | ---: | --- |
| Windows, one vs. eight cores | 3 | 0.00006104 | 0.00000812% | Meets L2 |
| Linux, one vs. eight cores | 3 | 0.00073242 | 0.00001523% | Meets L2 |
| Windows vs. Linux, one core | 3 | 0.00073242 | 0.00001320% | Meets L2 |
| Windows vs. Linux, eight cores | 3 | 0.00073242 | 0.00000914% | Meets L2 |

Across all 32 pairs, the observed envelope is 0.00073242 ft for WSE and 0.00001523% for relative discharge. Geometry and wet/dry extent matched in every pair. All pairs meet L2, and 15 also meet L1.

## Proposed equivalence tiers

Use the most stringent tier reached and identify the reference build, inputs, mode, cores, and metrics when reporting a comparison.

| Tier | Criterion |
| --- | --- |
| L1 exact | Bitwise agreement against a pinned Windows HEC-RAS 7.0.2 native result using the same frozen inputs, reproducibility mode, and effective core counts. |
| L2 | Maximum WSE difference within 0.01 ft and relative discharge within 0.1%, with existing volume-accounting and wet/dry checks applied. |
| Envelope | For the named case, the measured difference from the pinned native is within the HEC-RAS spread observed across the tested cores, platforms, and modes, including any spread among repeats at fixed settings. Report each comparable metric, its measured limit, and the number of native pairs. |

The observed envelope is a lower bound on HEC-RAS variation, measured with two platforms, two core settings, three modes, and one host per platform. Additional configurations can only expand the measured envelope, which applies only to its own case and metric. An envelope claim requires signed differences free of systematic bias, such as persistent one-sided error or growth over time.

For example, the maximum observed WSE differences across the 32 native pairs per case were 0.162720 ft for Chippewa SWE-ELM and 0.012573 ft for BaldEagleCrkMulti2D p17. Their corresponding maximum relative discharge differences were 0.013385% and 0.316829%. Retain L1 or L2 for comparisons that meet those criteria.

## Compare your own models

1. Freeze the plan, geometry, forcing and output schedule. Save a copy of the compiled input used by the solver.
2. Pin the release, operating system, mode, and effective 1D and per-area 2D cores. Record CPU affinity when it affects the effective counts. [HEC-RAS 7.0 User's Manual: Parallelization CPU Affinity](https://www.hec.usace.army.mil/confluence/rasdocs/rasum/7.0/working-with-hec-ras/parallelization-cpu-affinity)
3. Repeat the run at fixed settings to establish the reference. Some HEC-RAS 7.0.2 cases fail bitwise repeatability with multiple cores. Compare aligned output times, WSE, discharge, wet/dry extent, and volume accounting.
4. If comparing a different platform or core setting, measure HEC-RAS variation for the same case. Record the exact settings and number of pairs behind each metric and name the equivalence tier reached.
