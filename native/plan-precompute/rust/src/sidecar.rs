//! Sidecar encoder for the qualified 7.0.1 Ether Hollow 2D-only profile.
//!
//! Native comparison establishes the fixed positional records and synthetic
//! river/reach scaffold for this profile. Treat those records as versioned
//! constants until controlled cases establish their general field mappings.

use std::fs;
use std::path::Path;

const RELEASE: &str = "HEC-RAS 7.0.1 June 2026";

pub struct Sidecars {
    pub boundary: Vec<u8>,
    pub execution: Vec<u8>,
}

/// Encode the two sidecars from the four source text files for this fixture.
pub fn compile(
    project_path: &Path,
    plan_path: &Path,
    geometry_path: &Path,
    unsteady_path: &Path,
) -> Result<Sidecars, String> {
    let read = |path: &Path| {
        fs::read_to_string(path).map_err(|err| format!("cannot read {}: {err}", path.display()))
    };
    let project = read(project_path)?;
    let plan = read(plan_path)?;
    let geometry = read(geometry_path)?;
    let unsteady = read(unsteady_path)?;

    let project_name = project_path
        .file_stem()
        .and_then(|name| name.to_str())
        .ok_or("project basename is missing or invalid")?;
    let project_title = value(&project, "Proj Title")?;
    let plan_title = value(&plan, "Plan Title")?;
    let short_id = value(&plan, "Short ID")?;
    for (key, text) in [
        ("project basename", project_name),
        ("project title", project_title),
        ("plan title", plan_title),
        ("plan short ID", short_id),
    ] {
        if text.is_empty()
            || !text
                .bytes()
                .all(|byte| byte == b' ' || byte.is_ascii_graphic())
        {
            return Err(format!("{key} must be printable ASCII"));
        }
    }
    if short_id.len() > 64 {
        return Err("plan short ID exceeds the 64-byte field".into());
    }
    let geom_ref = value(&plan, "Geom File")?;
    let flow_ref = value(&plan, "Flow File")?;
    if geometry_path.extension().and_then(|name| name.to_str()) != Some(geom_ref)
        || unsteady_path.extension().and_then(|name| name.to_str()) != Some(flow_ref)
    {
        return Err("the geometry and unsteady files must match the selected plan".into());
    }
    if project_name != "EtherHollow"
        || !project.lines().any(|line| line == "English Units")
        || value(&plan, "Program Version")? != "7.01"
        || value(&plan, "UNET D2 Equation")? != "1"
        || value(&unsteady, "Use Restart")? != "0"
        || value(&unsteady, "Precipitation Mode")? != "Disable"
        || value(&unsteady, "Wind Mode")? != "Disable"
        || unsteady.lines().any(|line| line.trim() == "Use DSS=True")
        || values(&unsteady, "Boundary Location").count() != 3
        || values(&unsteady, "Flow Hydrograph").count() != 1
        || values(&unsteady, "Friction Slope").count() != 1
    {
        return Err(
            "sidecar profile is restricted to the Ether Hollow 7.0.1 inline 2D fixture".into(),
        );
    }
    let area = value(&geometry, "Storage Area")?
        .split(',')
        .next()
        .unwrap_or_default()
        .trim();
    let perimeter_len = value(&geometry, "Storage Area Surface Line")?
        .parse::<u32>()
        .map_err(|_| "invalid storage-area perimeter count")?;
    if area != "DebrisFlowArea"
        || perimeter_len != 317
        || value(&geometry, "Storage Area Is2D")? != "-1"
    {
        return Err("geometry does not match the qualified 2D area".into());
    }
    let compute = interval(&plan, "Computation Interval")?;
    let profile = interval(&plan, "Instantaneous Interval")?;
    let hydrograph = interval(&plan, "Output Interval")?;
    let window: Vec<_> = value(&plan, "Simulation Date")?
        .split(',')
        .map(str::trim)
        .collect();
    let [start_date, start_time, end_date, end_time] = window.as_slice() else {
        return Err("simulation date requires two dates and two times".into());
    };
    let (start_date, start_time) = ras_date(start_date, start_time)?;
    let (end_date, end_time) = ras_date(end_date, end_time)?;

    let boundary = [
        RELEASE,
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
        " 3.1E+38",
        "       1       1       0       0",
        "       0       0",
        "       F",
        "Project Title, Plan Title and Plan ShortID",
        project_title,
        plan_title,
        &format!("{short_id:<64}"),
        "Job Control Information",
        &format!("  Computation Interval  = {compute}"),
        "  Warmup Interval       =  0 ",
        &format!("  Instantaneous Profile = {profile}"),
        &format!("  Hydrograph Interval   = {hydrograph}"),
        "  Theta Simulation      =        1",
        "  Theta Warmup          =        1",
        "  Friction Slope Method =        2",
        "  Maximum Iterations    =       20",
        "  Max Iter WOImprovement=        0",
        "  Number Warmup Steps   =        0",
        "  Abort DZ Tolerance    =      100",
        "  DZ Tolerance          =      .02",
        "  DZSA Tolerance        =      .02",
        "  DQ Tolerance          =  3.1E+38",
        "  Weir Flow Stability   =        2",
        "  Spillway Stability    =        1",
        "  Write Restart File    =        F       F",
        "  Echo Input TS         =        F",
        "  Echo Parameters       =        F",
        "  Echo Output TS        =        F",
        "  DSS Message Level     =        4",
        "  Write HDF5 File       =        T",
        "  Write DSS File        =        T",
        &format!("{project_name}.dss"),
        "Computational Time Window",
        &format!("  Start Date/Time       = {start_date} {start_time}"),
        &format!("  End Date/Time         = {end_date} {end_time}"),
        "Initial Conditions (use restart file?)",
        "       F",
        "Log File Information",
        "       T-3.4E+38 3.4E+38",
        "Computation Level Output",
        &format!("       F-3.4E+38 3.4E+38       F       F       F       F       F       F       F       F       F{hydrograph:>8}"),
        "Mixed Flow - Acceleration term reduction based on Froude number",
        "       F       4      .8       1",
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
        "       0",
    ].join("\r\n") + "\r\n";

    let section = [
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
    ].join("\r\n");
    let execution = [
        RELEASE,
        "Section - Arrays Sizes",
        &format!("{short_id:<64}"),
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
        "       1       1       1       F       F       1",
        "Section - Junction Information",
        "Section - Reach Boundaries",
        "       T       T       2       3        Fake River             F       F",
        "Section - Encroachment Data",
        "Section - Observed Water Surface Data",
        "Section - Roughness Change Factors",
        "Section - Breach Data",
        "Section - Storage Area Data",
        &format!("SA     8{area:>70}  "),
        &format!("                       0{perimeter_len:>8}       T"),
        "Section - Storage Area Connection Data",
        "Section - Pump Station Data",
        "Section - River Reach Data",
        "NODE   1Fake Reach      100                  100               0                                                ",
        &section,
        "NODE   1Fake Reach      0                                      0                                                ",
        &section,
    ].join("\r\n") + "\r\n";

    Ok(Sidecars {
        boundary: boundary.into_bytes(),
        execution: execution.into_bytes(),
    })
}

fn values<'a>(source: &'a str, key: &'a str) -> impl Iterator<Item = &'a str> {
    source.lines().filter_map(move |line| {
        let (name, value) = line.split_once('=')?;
        (name.trim() == key).then(|| value.trim())
    })
}

fn value<'a>(source: &'a str, key: &'a str) -> Result<&'a str, String> {
    let mut found = values(source, key);
    let first = found.next().ok_or_else(|| format!("missing {key}"))?;
    if found.next().is_some() {
        return Err(format!("duplicate {key}"));
    }
    Ok(first)
}

fn interval<'a>(source: &'a str, key: &'a str) -> Result<&'a str, String> {
    let text = value(source, key)?;
    if !text.is_empty() && text.len() <= 8 && text.bytes().all(|byte| byte.is_ascii_alphanumeric())
    {
        Ok(text)
    } else {
        Err(format!("invalid {key}"))
    }
}

fn ras_date(date: &str, time: &str) -> Result<(String, String), String> {
    const MONTH_NAMES: [&str; 12] = [
        "Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
    ];
    if !date.is_ascii() || date.len() != 9 || time.len() != 4 {
        return Err("invalid simulation date or time width".into());
    }
    let mut day: u32 = date[..2].parse().map_err(|_| "invalid simulation day")?;
    let mut month = MONTH_NAMES
        .iter()
        .position(|name| name.eq_ignore_ascii_case(&date[2..5]))
        .ok_or("invalid simulation month")?;
    let mut year: u32 = date[5..].parse().map_err(|_| "invalid simulation year")?;
    let digits = time.bytes().all(|byte| byte.is_ascii_digit());
    if !digits {
        return Err("simulation time must contain four digits".into());
    }
    let hour: u32 = time[..2].parse().map_err(|_| "invalid simulation hour")?;
    let minute: u32 = time[2..].parse().map_err(|_| "invalid simulation minute")?;
    if year == 0
        || day == 0
        || day > month_length(year, month)
        || hour > 24
        || minute > 59
        || (hour == 24 && minute != 0)
    {
        return Err("simulation date or time is outside its valid range".into());
    }

    let mut output_time = time;
    if time == "0000" {
        output_time = "2400";
        if day > 1 {
            day -= 1;
        } else {
            if month == 0 {
                month = 11;
                year = year
                    .checked_sub(1)
                    .filter(|value| *value > 0)
                    .ok_or("simulation time precedes the supported calendar")?;
            } else {
                month -= 1;
            }
            day = month_length(year, month);
        }
    }
    Ok((
        format!("{day:02}{}{year:04}", MONTH_NAMES[month]),
        output_time.into(),
    ))
}

fn month_length(year: u32, month: usize) -> u32 {
    match month {
        1 if year.is_multiple_of(4) && (!year.is_multiple_of(100) || year.is_multiple_of(400)) => {
            29
        }
        1 => 28,
        3 | 5 | 8 | 10 => 30,
        _ => 31,
    }
}
