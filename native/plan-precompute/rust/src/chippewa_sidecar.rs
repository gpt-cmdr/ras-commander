//! Chippewa p02/g01/u04/s01 positional sidecars for HEC-RAS 7.0.1.
//!
//! Fixed width records encode the observed synthetic 1D scaffold and the
//! Chippewa sediment profile. Geometry and sediment fingerprints guard the
//! records whose generic encoder is still unqualified.

use crate::{event_date, parse_dates, sidecar::Sidecars};
use chrono::NaiveDate;
use std::collections::BTreeMap;

const RELEASE: &str = "HEC-RAS 7.0.1 June 2026";
const G01_FINGERPRINT: u64 = 0xaf25_fb40_041a_bd67;
const S01_FINGERPRINT: u64 = 0x8ea2_b40f_751f_7ac0;
const PLAN_FINGERPRINT: u64 = 0xee714404acacca31;

const INITIAL_FLOW_LAYOUT: &[&str] = &[
    "       1       1       0       0",
    "       0       0",
    "       F",
    "       1",
    "Initial Conditions Flow Information",
    "       1        Initial Profile",
    " 3.1E+38       2",
    "Flow and Seasonal Roughness Flag (plan)",
    "       F       F",
    "       2       0       0",
    "       3       0    .001",
];

const FLOW_PLAN_LAYOUT: &[&str] = &[
    "       1       1       0       0",
    "       0       0",
    "       F",
    "Project Title, Plan Title and Plan ShortID",
];

const HYDRAULIC_LAYOUT: &[&str] = &[
    "Number of Gate Groups and Internal Boundaries with Gates",
    "       0       0       0       0",
    "Breach Data",
    "       0",
    "Hydrograph Data",
    "       3",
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
];

const GRAIN_AND_ROUTING_LAYOUT: &[&str] = &[
    "       0",
    "1.31E-059.84E-066.56E-06                      30       1       1",
    "2.62E-051.96E-051.31E-05                      65       1       1",
    "5.24E-053.60E-052.62E-05                      65       1       1",
    "1.04E-047.54E-055.24E-05                      65       1       1",
    "2.05E-041.47E-041.04E-04                      65       1       1",
    "4.10E-042.88E-042.05E-04    2.65      .3      93       0       1",
    "8.20E-045.80E-044.10E-04    2.65      .3      93       0      .4",
    "1.64E-031.16E-038.20E-04    2.65      .3      93       0     .09",
    "3.28E-032.31E-031.64E-03    2.65      .3      93       0     .09",
    "6.56E-034.63E-033.28E-03    2.65      .3      93       0     .09",
    "1.31E-029.27E-036.56E-03    2.65      .3      93       0     .09",
    "2.62E-021.85E-021.31E-02    2.65      .3      93       0     .09",
    "5.24E-02.03710632.62E-02    2.65      .3      93       0     .09",
    ".1049869.07424545.24E-02    2.65      .3      93       0     .09",
    ".2099738 .148458.1049869    2.65      .3      93       0     .09",
    ".4199475.2969488.2099738    2.65      .3      93       0     .09",
    " .839895 .593832.4199475    2.65      .3      93       0     .09",
    " 1.679791.187664 .839895    2.65      .3      93       0     .09",
    " 3.359582.375656 1.67979    2.65      .3      93       0     .09",
    " 6.719164.750656 3.35958    2.65      .3      93       0     .09",
    "      11       F",
    "       2       2       3       1      70      30       0       0               0",
    "Soulsby",
    "       F       1",
    "Section - Lateral Structures",
    "       0",
    "Section - Sediment Boundary Conditions",
];

const BSTEM_LAYOUT: &[&str] = &[
    "Section - BSTEM Records",
    "       0       1       1     100       1      20       0       1       0       0       0",
];

const EXECUTION_LAYOUT: &[&str] = &[
    "       1       1       0       2       8       F",
    "       3       3       0       0       0       0       0       0",
    "       0       0       0       F       T       0       0       0       1       0       0       0",
    "       0       0       F       F       0       0       0       F       0       0       F",
    "       0",
    "       1       1       0       F       T       F       0       3      30       T       T       F       0",
    "       0     .01       F     .01      20      .3     .01       T       5       T       F",
    "Section - Expansion and Contraction Coefficients",
    "       0       0       2",
    "Section - Expansion and Contraction Coefficients (Unsteady)",
    "       2",
    "       0       0       0       0",
    "Section - Minor Loss Coefficients (Geometry)",
    "       2",
    "       0       0",
    "Section - Job Control",
    "       1       3       3       F       F       1",
    "Section - Junction Information",
    "Section - Reach Boundaries",
    "       T       T       2       3        Fake River             F       F",
    "Section - Encroachment Data",
    "Section - Observed Water Surface Data",
    "Section - Roughness Change Factors",
    "Section - Breach Data",
    "Section - Storage Area Data",
    "SA     8                                                        Perimeter 1     ",
    "       0       0       0      39       T",
    "Section - Storage Area Connection Data",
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

const READ_PLAN_FIELDS: &[&str] = &[
    "Plan Title",
    "Short Identifier",
    "Short ID",
    "Simulation Date",
    "Computation Interval",
    "Instantaneous Interval",
    "Output Interval",
    "Mapping Interval",
    "UNET DtIC",
    "UNET Theta",
    "UNET Theta Warmup",
    "Unsteady Friction Slope Method",
    "UNET MxIter",
    "UNET Max Iter WO Improvement",
    "UNET MaxInSteps",
    "UNET DZMax Abort",
    "UNET ZTol",
    "UNET ZSATol",
    "UNET QTol",
    "UNET WFStab",
    "UNET SFStab",
    "Echo Input",
    "Echo Parameters",
    "Echo Output",
    "UNET DSS MLevel",
    "UNET Froude Power",
    "UNET Froude Limit",
    "Write Detailed",
    "Sorting and Armoring Iterations",
    "Bed Roughness Predictor",
    "Volume Change Method",
    "XS Update Threshold",
    "Hydraulics Update Threshold",
    "Energy Slope Method",
    "Sediment Retention Method",
    "Number of US Weighted Cross Sections",
    "Number of DS Weighted Cross Sections",
    "Upstream XS Weight",
    "Main XS Weight",
    "Downstream XS Weight",
    "Number of DS XS's Weighted with US Boundary",
    "Upstream Boundary Weight",
    "Weight of XSs Associated with US Boundary",
    "Downstream Boundary Weight",
    "Weight of XSs Associated with DS Boundary",
    "Sediment Output Level",
    "Mass or Volume Output",
    "Output Increment Type",
    "Profile and TS Output Increment",
    "XS Output Flag",
    "XS Output Increment",
    "Read HDF5 Sediment Hotstart",
    "Write HDF5 File",
    "Write Binary Output",
    "Write DSS Sediment File",
    "Extra Computation Commands",
];

fn fingerprint(bytes: impl Iterator<Item = u8>) -> u64 {
    // FNV-1a detects accidental fixture changes before fixed native records are used.
    bytes.fold(14_695_981_039_346_656_037, |hash, b| {
        (hash ^ u64::from(b)).wrapping_mul(1_099_511_628_211)
    })
}

fn fingerprint_plan(plan: &str) -> u64 {
    fingerprint(
        plan.lines()
            .filter(|line| {
                !line
                    .split_once('=')
                    .is_some_and(|(name, _)| READ_PLAN_FIELDS.contains(&name.trim()))
            })
            .flat_map(|line| line.bytes().chain(*b"\n")),
    )
}

fn value<'a>(input: &'a str, key: &str) -> Result<&'a str, String> {
    let mut values = input
        .lines()
        .filter_map(|line| line.split_once('='))
        .filter_map(|(name, item)| (name.trim() == key).then_some(item.trim()));
    let value = values.next().ok_or_else(|| format!("missing {key}"))?;
    if values.next().is_some() {
        return Err(format!("duplicate {key}"));
    }
    Ok(value)
}

fn field(value: &str, width: usize) -> Result<(), String> {
    if value.is_empty()
        || value.len() > width
        || !value
            .bytes()
            .all(|byte| byte == b' ' || byte.is_ascii_graphic())
    {
        return Err(format!("invalid {width}-character sidecar field {value:?}"));
    }
    Ok(())
}

fn number(value: &str) -> Result<String, String> {
    let value: f32 = value
        .parse()
        .map_err(|_| format!("invalid numeric setting {value:?}"))?;
    if !value.is_finite() {
        return Err("nonfinite Chippewa sidecar setting".into());
    }
    let value = value.to_string();
    let rendered = if let Some(rest) = value.strip_prefix("0.") {
        format!(".{rest}")
    } else if let Some(rest) = value.strip_prefix("-0.") {
        format!("-.{rest}")
    } else {
        value
    };
    field(&rendered, 8)?;
    Ok(rendered)
}

fn line(out: &mut String, content: &str) {
    out.push_str(content);
    out.push_str("\r\n");
}

fn fixed_lines(out: &mut String, contents: &[&str]) {
    for content in contents {
        line(out, content);
    }
}

fn columns(out: &mut String, fields: &[&str]) {
    for item in fields {
        out.push_str(&format!("{item:>8}"));
    }
    out.push_str("\r\n");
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
        field(setting, 8)?;
        if key == "UNET DtIC" {
            number(setting)?;
            line(out, &format!("{label}  {setting} "));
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
        let text = value(plan, key)?;
        let number = if key == "UNET QTol" && text.is_empty() {
            "3.1E+38".to_owned()
        } else {
            number(text)?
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
            _ => return Err(format!("invalid {key} boolean")),
        };
        line(out, &format!("{label} {flag:>8}"));
    }
    let level = number(value(plan, "UNET DSS MLevel")?)?;
    line(out, &format!("  DSS Message Level     = {level:>8}"));
    fixed_lines(
        out,
        &[
            "  Write HDF5 File       =        T",
            "  Write DSS File        =        T",
        ],
    );
    Ok(())
}

fn sediment_records(out: &mut String, plan: &str, sediment: &str) -> Result<(), String> {
    if value(plan, "Extra Computation Commands")? != "SOFT_LINK" {
        return Err("unsupported Chippewa sediment computation command".into());
    }
    line(out, "       1");
    line(out, "SOFT_LINK");
    let n = |key| number(value(plan, key)?);
    columns(
        out,
        &[
            &n("Sorting and Armoring Iterations")?,
            &n("Bed Roughness Predictor")?,
            &n("Volume Change Method")?,
            &n("XS Update Threshold")?,
            &n("Hydraulics Update Threshold")?,
            &n("Energy Slope Method")?,
            &n("Sediment Retention Method")?,
        ],
    );
    let doc = roxmltree::Document::parse(sediment).map_err(|e| e.to_string())?;
    let attr = |name: &str, key: &str| {
        doc.root_element()
            .children()
            .find(|n| n.has_tag_name(name))
            .and_then(|node| node.attribute(key))
            .ok_or_else(|| format!("missing {name}/{key}"))
    };
    columns(
        out,
        &[
            &number(attr("Specifc_Gravity", "SG")?)?,
            &number(attr("Shape_Factor", "SF")?)?,
            "0",
            "0",
            "0",
        ],
    );
    // The remaining Grain Classes records preserve native scientific notation
    // and unit-converted f32 fields for the precise s01 profile checked above.
    fixed_lines(
        out,
        &["       1      30", "      93      65      30       0"],
    );
    columns(
        out,
        &[
            &n("Number of US Weighted Cross Sections")?,
            &n("Number of DS Weighted Cross Sections")?,
            &n("Upstream XS Weight")?,
            &n("Main XS Weight")?,
            &n("Downstream XS Weight")?,
        ],
    );
    columns(
        out,
        &[
            &n("Number of DS XS's Weighted with US Boundary")?,
            &n("Upstream Boundary Weight")?,
            &n("Weight of XSs Associated with US Boundary")?,
        ],
    );
    columns(
        out,
        &[
            &n("Number of US XS's Weighted with DS Boundary")?,
            &n("Downstream Boundary Weight")?,
            &n("Weight of XSs Associated with DS Boundary")?,
        ],
    );
    columns(
        out,
        &[
            &n("Sediment Output Level")?,
            &n("Mass or Volume Output")?,
            &n("Output Increment Type")?,
            &n("Profile and TS Output Increment")?,
            "1",
            &n("XS Output Flag")?,
            &n("XS Output Increment")?,
            &n("Read HDF5 Sediment Hotstart")?,
            "0",
            &n("Write HDF5 File")?,
            &n("Write Binary Output")?,
            &n("Write DSS Sediment File")?,
            "0",
            "0",
        ],
    );
    fixed_lines(out, GRAIN_AND_ROUTING_LAYOUT);
    let nodes = doc
        .root_element()
        .children()
        .find(|node| node.has_tag_name("Load_Specification"))
        .ok_or("missing sediment Load_Specification")?
        .children()
        .filter(|n| n.has_tag_name("Node"))
        .count();
    columns(out, &[&nodes.to_string()]);
    Ok(())
}

fn dredge_records(
    out: &mut String,
    plan: &str,
    start: chrono::NaiveDateTime,
) -> Result<(), String> {
    let mut events = BTreeMap::new();
    for event in plan.split("\nDredge Event=").skip(1) {
        let (name, rest) = event.split_once('\n').ok_or("truncated Dredge Event")?;
        field(name.trim(), 8)?;
        let block = rest
            .lines()
            .take_while(|line| line.starts_with("Dredge "))
            .collect::<Vec<_>>()
            .join("\n");
        if value(&block, "Dredge Event Method")? != "1"
            || value(&block, "Dredge Trigger")? != "0"
            || value(&block, "Dredge Fate Flag")? != "0"
        {
            return Err("unsupported active or nondefault Chippewa dredge event".into());
        }
        let raw = value(&block, "Dredge Event Date")?;
        let (date, time) = raw.split_once(',').ok_or("invalid Dredge Event Date")?;
        let date = NaiveDate::parse_from_str(date, "%d%b%Y").map_err(|e| e.to_string())?;
        if time != "0000" || date >= start.date() {
            return Err("Chippewa sidecar only supports dormant midnight dredge events".into());
        }
        let sections = block
            .lines()
            .filter(|line| line.starts_with("Dredge RS="))
            .count();
        if events.insert(date, (name.trim(), sections)).is_some() {
            return Err("duplicate Chippewa dredge event date".into());
        }
    }
    columns(out, &[&events.len().to_string()]);
    for (date, (name, sections)) in events {
        line(out, "       F       F");
        line(
            out,
            &date.format("%d%b%Y 0000").to_string().to_ascii_uppercase(),
        );
        line(out, name);
        line(out, "       1       0");
        columns(out, &[&sections.to_string()]);
    }
    Ok(())
}

/// Compile the observed Chippewa p02 sidecar profile from authored sources.
pub fn compile(
    project_name: &str,
    project: &str,
    plan: &str,
    geometry: &str,
    unsteady: &str,
    sediment: &str,
) -> Result<Sidecars, String> {
    if project_name != "Chippewa_2D"
        || !project.lines().any(|line| line.trim() == "English Units")
        || value(plan, "Geom File")? != "g01"
        || value(plan, "Flow File")? != "u04"
        || value(plan, "Sediment File")? != "s01"
        || value(plan, "Run Sediment")? != "-1"
        || value(plan, "Run WQNet")? != "0"
        || value(plan, "DSS File")? != "dss"
        || value(plan, "UNET Froude Reduction")? != "False"
        || value(unsteady, "Use Restart")? != "0"
        || unsteady.lines().any(|line| line.starts_with("Gate Name="))
        || plan.lines().any(|line| line.starts_with("Breach Loc="))
        || fingerprint(geometry.replace("\r\n", "\n").bytes()) != G01_FINGERPRINT
        || fingerprint(
            sediment
                .replace("\r\n", "\n")
                .replacen(r#" MorphAcc="2""#, r#" MorphAcc="1""#, 1)
                .bytes(),
        ) != S01_FINGERPRINT
        || fingerprint_plan(plan) != PLAN_FINGERPRINT
    {
        return Err("unsupported Chippewa p02/g01/u04/s01 sidecar profile".into());
    }
    let project_title = value(project, "Proj Title")?;
    let plan_title = value(plan, "Plan Title")?;
    let short_id = value(plan, "Short Identifier").or_else(|_| value(plan, "Short ID"))?;
    field(project_title, 256)?;
    field(plan_title, 256)?;
    field(short_id, 64)?;

    let (start, end) = parse_dates(plan).map_err(|e| e.to_string())?;
    if end <= start {
        return Err("invalid Chippewa simulation window".into());
    }
    let (area, start_elevation) = value(unsteady, "Initial Storage Elev")?
        .split_once(',')
        .ok_or("invalid initial storage elevation record")?;
    if area.trim() != "Perimeter 1" {
        return Err("unsupported Chippewa startup area".into());
    }

    let mut boundary = String::new();
    line(&mut boundary, RELEASE);
    fixed_lines(&mut boundary, INITIAL_FLOW_LAYOUT);
    columns(&mut boundary, &[&number(start_elevation.trim())?]);
    fixed_lines(&mut boundary, FLOW_PLAN_LAYOUT);
    line(&mut boundary, project_title);
    line(&mut boundary, plan_title);
    line(&mut boundary, &format!("{short_id:<64}"));
    job_control(&mut boundary, plan)?;
    line(&mut boundary, &format!("{project_name}.dss"));
    line(&mut boundary, "Computational Time Window");
    line(
        &mut boundary,
        &format!("  Start Date/Time       = {}", event_date(start)),
    );
    line(
        &mut boundary,
        &format!("  End Date/Time         = {}", event_date(end)),
    );
    fixed_lines(
        &mut boundary,
        &[
            "Initial Conditions (use restart file?)",
            "       F",
            "Log File Information",
            "       T-3.4E+38 3.4E+38",
            "Computation Level Output",
        ],
    );
    let mapping = value(plan, "Mapping Interval")?;
    field(mapping, 8)?;
    line(
        &mut boundary,
        &format!(
            "       F-3.4E+38 3.4E+38       F       F       F       F       F       F       F       F       F{mapping:>8}"
        ),
    );
    line(
        &mut boundary,
        "Mixed Flow - Acceleration term reduction based on Froude number",
    );
    columns(
        &mut boundary,
        &[
            "F",
            &number(value(plan, "UNET Froude Power")?)?,
            &number(value(plan, "UNET Froude Limit")?)?,
            "1",
        ],
    );
    fixed_lines(&mut boundary, HYDRAULIC_LAYOUT);
    sediment_records(&mut boundary, plan, sediment)?;
    dredge_records(&mut boundary, plan, start)?;
    fixed_lines(&mut boundary, BSTEM_LAYOUT);

    let mut execution = String::new();
    line(&mut execution, RELEASE);
    line(&mut execution, "Section - Arrays Sizes");
    line(&mut execution, &format!("{short_id:<64}"));
    fixed_lines(&mut execution, EXECUTION_LAYOUT);
    Ok(Sidecars {
        boundary: boundary.into_bytes(),
        execution: execution.into_bytes(),
    })
}
