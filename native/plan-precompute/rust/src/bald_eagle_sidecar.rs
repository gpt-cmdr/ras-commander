//! 7.0.1 sidecar encoder for the unchanged Bald Eagle g09 fixture.
//!
//! The constant records describe the native synthetic 1D scaffold and
//! compiled g09 connections. Fixture verification constrains their use to the
//! source geometry from the two observed native captures.

use crate::{breach, sidecar::Sidecars};
use chrono::{Duration, NaiveDate, NaiveDateTime, NaiveTime, Timelike};
use std::fmt::Write;

const RELEASE: &str = "HEC-RAS 7.0.1 June 2026";
const G09_FINGERPRINT: u64 = 0x2ca5_1ebe_10b1_90a3;

const BOUNDARY_PREFIX: &[&str] = &[
    "       1       1       0       0",
    "       0       0",
    "       F",
    "       1",
    "Initial Conditions Flow Information",
    "       1        Initial Profile",
    " 3.1E+38       3",
    "Flow and Seasonal Roughness Flag (plan)",
    "       F       F",
    "       2       0       0",
    "       3       0    .001",
    " 3.1E+38",
    "       1       1       0       0",
    "       0       0",
    "       F",
    "Project Title, Plan Title and Plan ShortID",
];

const BOUNDARY_SUFFIX: &[&str] = &[
    "Hydrograph Data",
    "       2",
    "       F       F       T       F       F               F",
    "Upstream Flow Hydrograph - River: Fake River  Reach: Fake Reach  RS: 100",
    "       2",
    "       0     100    8760     100",
    " 3.4E+38",
    "       F       F       F       T       F",
    "Downstream Normal Depth",
    "    .001",
    "Internal Observed Stage/Flow Boundaries",
    "       0",
    "Ground Water Interflows",
    "       0",
    "Old River Diversions",
    "       F",
    "Lateral Inflows, Ungaged Lateral Inflows, Outlet TS, and Observed DSS",
    "       0       0       0       0",
    "Stage and Flow Boundary and Ungaged Areas",
    "       0       0",
    "Time Slicing Parameters",
    "       F",
    "HYDROGRAPH LOCATIONS",
    " 0 ",
    "Rules (number of rule sets, number of lookbacks, number of tables)",
    "       0       0       0",
    "Extra Commands",
    "       0",
];

const EXECUTION_LAYOUT: &[&str] = &[
    "       1       1       0       7      20       F",
    "       4       7       0       1       0       0       1       0",
    "       0       1       0       F       T       1       0       0       1       0       0       0",
    "       1       0       F       F       0       0       0       F       0       0       F",
    "       0",
    "       1       1       0       F       T       F       0       4      30       T       T       F       0",
    "       0     .01       F     .01      20      .3     .01       T       5       T       F",
    "Section - Expansion and Contraction Coefficients",
    "       0       0       3",
    "Section - Expansion and Contraction Coefficients (Unsteady)",
    "       2",
    "       0       0       0       0",
    "Section - Minor Loss Coefficients (Geometry)",
    "       2",
    "       0       0",
    "Section - Job Control",
    "       1       1       1       F       F       1",
    "Section - Junction Information",
    "Section - Reach Boundaries",
    "       T       T       3       4        Fake River             F       F",
    "Section - Encroachment Data",
    "Section - Observed Water Surface Data",
    "Section - Roughness Change Factors",
    "Section - Breach Data",
    "Section - Storage Area Data",
    "SA     8                                                        BaldEagleCr     ",
    "       0       0       0     537       T",
    "Section - Storage Area Connection Data",
    "Conn   6                                                        Sayers Dam      ",
    "       T     3.1     .98       F              20       F       F       F       F",
    "     3.1       7       T       4               T       1       F     .02       F       F       F       F                      80               F       T       1",
    "       T       1       F       0       F       F       F       0       0       F      28      28       T",
    "   19315-8.0E-02   19316262.2394   19317504.0602   19318 737.709   19319962.6063",
    "   193201193.435   193211448.144   193221762.955   193231965.452   145132211.492",
    "   193242365.105   193252672.695   193262948.621   193273194.104   193283399.234",
    "   193293649.621   193303866.878   193314143.806   193324392.894   193334669.135",
    "   193344953.609   14836 5202.64   193355456.686   193365898.522   193376144.399",
    "   193386390.276   193396635.674   193406823.917",
    "   17727   17729   17731   17733   17735   17737   17739   17741   17743   17745",
    "   17747   17749   17751   17753   17755   17757   17759   17761   17763   17765",
    "   17767   13520   17771   17773   17775   17777   17779",
    "   19315-8.0E-02   19316262.2394   19317504.0602   19318 737.709   19319962.6063",
    "   193201193.435   193211448.144   193221762.955   193231965.452   145132211.492",
    "   193242365.105   193252672.695   193262948.621   193273194.104   193283399.234",
    "   193293649.621   193303866.878   193314143.806   193324392.894   193334669.135",
    "   193344953.609   14836 5202.64   193355456.686   193365898.522   193376144.399",
    "   193386390.276   193396635.674   193406823.917",
    "   17726   17728   17730   17732   17734   17736   17738   17740   17742   17744",
    "   17746   17748   17750   17752   17754   17756   17758   17760   17762   17764",
    "   17766   17721   17770   17772   17774   17776   17778",
    "-8.0E-02     683       0     683  1774.3     683  1774.3     657  2374.3     657",
    "  2374.3     6836823.917     683",
    " 3.4E+38",
    "Section - Gate Data",
    "Gate #1               15       7     593      .8       F       2       F       F",
    "Section - Hydraulic Gate Computation Data",
    "       0     .65       0       1      .5       3               F       F       F",
    "       F       F       F       1        ",
    "Section - Gate Opening Data",
    "       2      15",
    "Section - Gate Centerline Data",
    "       2",
    "    5258    5278",
    "Section - Pump Station Data",
    "Section - River Reach Data",
    "NODE   1Fake Reach      100                  100               0                                                ",
    "       1       F",
    "       4",
    "       0      10       0       0     100       0     100      10",
    "Section - XS Manning's/Roughness Data",
    "       1       F       F       0",
    "       0     .03",
    "       0       0       0       0       F       F       0     100       F       F       0       0       0       0",
    "       1       0       F",
    "       0     100       0",
    "       0       T",
    "       0       0       0",
    "      .5     .47      20",
    "NODE   1Fake Reach      0                                      0                                                ",
    "       1       F",
    "       4",
    "       0      10       0       0     100       0     100      10",
    "Section - XS Manning's/Roughness Data",
    "       1       F       F       0",
    "       0     .03",
    "       0       0       0       0       F       F       0     100       F       F       0       0       0       0",
    "       1       0       F",
    "       0     100       0",
    "       0       T",
    "       0       0       0",
    "      .5     .47      20",
];

fn value<'a>(text: &'a str, key: &str) -> Result<&'a str, String> {
    text.lines()
        .filter_map(|line| line.split_once('='))
        .find_map(|(candidate, item)| (candidate.trim() == key).then_some(item.trim()))
        .ok_or_else(|| format!("missing {key}"))
}

fn normalized_geometry_fingerprint(geometry: &str) -> u64 {
    // FNV-1a is an accidental-change check for the literal compiled layout.
    // Source and qualification captures have the same newline-normalized bytes.
    geometry
        .replace("\r\n", "\n")
        .bytes()
        .fold(14_695_981_039_346_656_037, |hash, byte| {
            (hash ^ u64::from(byte)).wrapping_mul(1_099_511_628_211)
        })
}

fn parse_dates(plan: &str) -> Result<(NaiveDateTime, NaiveDateTime), String> {
    let parts: Vec<_> = value(plan, "Simulation Date")?
        .split(',')
        .map(str::trim)
        .collect();
    let [date, time, end_date, end_time] = parts.as_slice() else {
        return Err("expected four simulation date fields".into());
    };
    let parse = |date: &str, time: &str| {
        let day = NaiveDate::parse_from_str(date, "%d%b%Y").map_err(|e| e.to_string())?;
        if time == "2400" {
            day.succ_opt()
                .and_then(|d| d.and_hms_opt(0, 0, 0))
                .ok_or_else(|| "simulation date overflow".to_owned())
        } else {
            let time = NaiveTime::parse_from_str(time, "%H%M").map_err(|e| e.to_string())?;
            Ok(day.and_time(time))
        }
    };
    Ok((parse(date, time)?, parse(end_date, end_time)?))
}

fn ras_date(date: NaiveDateTime) -> Result<String, String> {
    if date.hour() == 0 && date.minute() == 0 {
        let prior = date
            .checked_sub_signed(Duration::days(1))
            .ok_or("simulation window start outside supported calendar")?;
        Ok(prior.format("%d%b%Y 2400").to_string())
    } else {
        Ok(date.format("%d%b%Y %H%M").to_string())
    }
}

fn line(out: &mut String, content: &str) {
    out.push_str(content);
    out.push_str("\r\n");
}

fn extend_lines(out: &mut String, contents: &[&str]) {
    for content in contents {
        line(out, content);
    }
}

fn checked_field(value: &str, label: &str, width: usize) -> Result<(), String> {
    if value.is_empty()
        || value.len() > width
        || !value.bytes().all(|c| c == b' ' || c.is_ascii_graphic())
    {
        return Err(format!("invalid {label} field"));
    }
    Ok(())
}

fn numeric_field(value: &str) -> Result<String, String> {
    let numeric = value
        .parse::<f32>()
        .map_err(|_| format!("invalid numeric setting {value:?}"))?;
    if !numeric.is_finite() {
        return Err(format!("nonfinite numeric setting {value:?}"));
    }
    let format = numeric.to_string();
    let format = if let Some(rest) = format.strip_prefix("0.") {
        format!(".{rest}")
    } else if let Some(rest) = format.strip_prefix("-0.") {
        format!("-.{rest}")
    } else {
        format
    };
    checked_field(&format, "numeric", 8)?;
    Ok(format)
}

fn job_control(out: &mut String, plan: &str) -> Result<(), String> {
    line(out, "Job Control Information");
    for (label, key) in [
        ("  Computation Interval  =", "Computation Interval"),
        ("  Warmup Interval       =", "UNET DtIC"),
        ("  Instantaneous Profile =", "Instantaneous Interval"),
        ("  Hydrograph Interval   =", "Output Interval"),
    ] {
        let setting = value(plan, key)?;
        checked_field(setting, key, 8)?;
        if key == "UNET DtIC" {
            if setting != "0" {
                return Err("the observed g09 sidecar profile has no warmup interval".into());
            }
            line(out, "  Warmup Interval       =  0 ");
        } else {
            line(out, &format!("{label} {setting}"));
        }
    }
    for (label, key) in [
        ("  Theta Simulation      =", "UNET Theta"),
        ("  Theta Warmup          =", "UNET Theta Warmup"),
        (
            "  Friction Slope Method =",
            "Unsteady Friction Slope Method",
        ),
        ("  Maximum Iterations    =", "UNET MxIter"),
        ("  Max Iter WOImprovement=", "UNET Max Iter WO Improvement"),
        ("  Number Warmup Steps   =", "UNET MaxInSteps"),
        ("  Abort DZ Tolerance    =", "UNET DZMax Abort"),
        ("  DZ Tolerance          =", "UNET ZTol"),
        ("  DZSA Tolerance        =", "UNET ZSATol"),
        ("  DQ Tolerance          =", "UNET QTol"),
        ("  Weir Flow Stability   =", "UNET WFStab"),
        ("  Spillway Stability    =", "UNET SFStab"),
    ] {
        let setting = value(plan, key)?;
        let number = if key == "UNET QTol" && setting.is_empty() {
            "3.1E+38".to_owned()
        } else {
            numeric_field(setting)?
        };
        line(out, &format!("{label} {number:>8}"));
    }
    line(out, "  Write Restart File    =        F       F");
    for (label, key) in [
        ("  Echo Input TS         =", "Echo Input"),
        ("  Echo Parameters       =", "Echo Parameters"),
        ("  Echo Output TS        =", "Echo Output"),
    ] {
        let flag = match value(plan, key)? {
            "True" => 'T',
            "False" => 'F',
            _ => return Err(format!("invalid {key} flag")),
        };
        line(out, &format!("{label} {flag:>8}"));
    }
    let messages = numeric_field(value(plan, "UNET DSS MLevel")?)?;
    line(out, &format!("  DSS Message Level     = {messages:>8}"));
    extend_lines(
        out,
        &[
            "  Write HDF5 File       =        T",
            "  Write DSS File        =        T",
        ],
    );
    Ok(())
}

/// Compile original g09 plan profiles from text and externally bound node IDs.
pub fn compile(
    project_name: &str,
    project: &str,
    plan: &str,
    geometry: &str,
    unsteady: &str,
    connection_ids: &[(&str, u32)],
) -> Result<Sidecars, String> {
    if project_name != "BaldEagleDamBrk"
        || !project.lines().any(|line| line == "English Units")
        || value(plan, "Geom File")? != "g09"
        || !matches!(value(plan, "Flow File")?, "u03" | "u13")
        || value(plan, "DSS File")? != "dss"
        || value(plan, "Run Sediment")? != "0"
        || value(plan, "Run WQNet")? != "0"
        || value(plan, "UNET Froude Reduction")? != "False"
        || value(unsteady, "Use Restart")? != "0"
        || normalized_geometry_fingerprint(geometry) != G09_FINGERPRINT
        || connection_ids != [("Sayers Dam", 2)]
    {
        return Err("unsupported Bald Eagle g09 sidecar profile".into());
    }
    let project_title = value(project, "Proj Title")?;
    let plan_title = value(plan, "Plan Title")?;
    let short_id = value(plan, "Short Identifier").or_else(|_| value(plan, "Short ID"))?;
    checked_field(project_title, "project title", 256)?;
    checked_field(plan_title, "plan title", 256)?;
    checked_field(short_id, "short identifier", 64)?;

    let (start, end) = parse_dates(plan)?;
    let duration = end.signed_duration_since(start).num_minutes();
    if duration <= 0 || duration % 60 != 0 {
        return Err("the g09 inline gate profile requires a positive whole-hour window".into());
    }
    let duration_hours = u32::try_from(duration / 60).map_err(|_| "simulation window too long")?;
    let gates = breach::encode_boundary_gate_section(unsteady, duration_hours, connection_ids)?;
    let breaches = breach::parse_breaches(plan, geometry)?;
    let breach_section = breach::encode_boundary_breach_section(&breaches, connection_ids)?;

    let mut boundary = String::new();
    line(&mut boundary, RELEASE);
    extend_lines(&mut boundary, BOUNDARY_PREFIX);
    line(&mut boundary, project_title);
    line(&mut boundary, plan_title);
    line(&mut boundary, &format!("{short_id:<64}"));
    job_control(&mut boundary, plan)?;
    line(&mut boundary, &format!("{project_name}.dss"));
    line(&mut boundary, "Computational Time Window");
    line(
        &mut boundary,
        &format!("  Start Date/Time       = {}", ras_date(start)?),
    );
    line(
        &mut boundary,
        &format!("  End Date/Time         = {}", ras_date(end)?),
    );
    extend_lines(
        &mut boundary,
        &[
            "Initial Conditions (use restart file?)",
            "       F",
            "Log File Information",
            "       T-3.4E+38 3.4E+38",
            "Computation Level Output",
        ],
    );
    let mapping_interval = value(plan, "Mapping Interval")?;
    checked_field(mapping_interval, "mapping interval", 8)?;
    write!(boundary,
        "       F-3.4E+38 3.4E+38       F       F       F       F       F       F       F       F       F{mapping_interval:>8}\r\n"
    ).map_err(|_| "could not write computation level output")?;
    extend_lines(
        &mut boundary,
        &[
            "Mixed Flow - Acceleration term reduction based on Froude number",
            "       F      10       1       1",
        ],
    );
    let gates = std::str::from_utf8(&gates).map_err(|e| e.to_string())?;
    boundary.push_str(gates);
    let breach_section = std::str::from_utf8(&breach_section).map_err(|e| e.to_string())?;
    boundary.push_str(breach_section);
    extend_lines(&mut boundary, BOUNDARY_SUFFIX);

    let mut execution = String::new();
    line(&mut execution, RELEASE);
    line(&mut execution, "Section - Arrays Sizes");
    line(&mut execution, &format!("{short_id:<64}"));
    extend_lines(&mut execution, EXECUTION_LAYOUT);
    Ok(Sidecars {
        boundary: boundary.into_bytes(),
        execution: execution.into_bytes(),
    })
}
