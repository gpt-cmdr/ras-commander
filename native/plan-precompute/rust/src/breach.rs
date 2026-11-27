//! HEC-RAS 7.0.1 breach metadata and the observed SA/2D boundary records.

use std::collections::{HashMap, HashSet};

#[derive(Debug)]
pub enum BreachLocation {
    Connection(String),
    RiverStation {
        river: String,
        reach: String,
        station: String,
    },
}

#[derive(Debug)]
pub struct BreachGeometry {
    pub center_station: f32,
    pub bottom_width: f32,
    pub bottom_elevation: f32,
    pub left_slope: f32,
    pub right_slope: f32,
    pub piping: bool,
    pub piping_coefficient: f32,
    pub piping_elevation: Option<f32>,
    pub formation_hours: f32,
    pub weir_coefficient: Option<f32>,
}

#[derive(Debug)]
pub struct Breach {
    pub location: BreachLocation,
    pub enabled: bool,
    pub resolved_connection: bool,
    pub method: u32,
    pub geometry: BreachGeometry,
    pub trigger_stage: Option<f32>,
    pub progression: Vec<(f32, f32)>,
    pub source_records: Vec<String>,
    supported_stage_trigger: bool,
    supported_growth: bool,
}

impl Breach {
    pub fn metadata_name(&self) -> String {
        match &self.location {
            BreachLocation::Connection(name) => format!("Connection|{name}"),
            BreachLocation::RiverStation {
                river,
                reach,
                station,
            } => format!("UnknownType|{river}|{reach}|{station}"),
        }
    }
}

fn fields(value: &str) -> Vec<&str> {
    value.split(',').map(str::trim).collect()
}

fn boolean(value: &str) -> Result<bool, String> {
    match value {
        "True" | "-1" => Ok(true),
        "False" | "0" => Ok(false),
        _ => Err(format!("invalid breach boolean {value:?}")),
    }
}

fn finite(value: &str, label: &str) -> Result<f32, String> {
    value
        .parse::<f32>()
        .ok()
        .filter(|number| number.is_finite())
        .ok_or_else(|| format!("invalid {label} value {value:?}"))
}

fn optional(value: Option<&&str>, label: &str) -> Result<Option<f32>, String> {
    value
        .copied()
        .filter(|x| !x.is_empty())
        .map(|x| finite(x, label))
        .transpose()
}

fn progression_row(line: &str) -> Result<Vec<f32>, String> {
    if line.is_ascii() && line.len().is_multiple_of(8) {
        return line
            .as_bytes()
            .as_chunks::<8>()
            .0
            .iter()
            .map(|field| finite(std::str::from_utf8(field).unwrap().trim(), "progression"))
            .collect();
    }
    line.split_whitespace()
        .map(|value| finite(value, "progression"))
        .collect()
}

fn metadata_component(value: &str) -> bool {
    !value.is_empty() && value.is_ascii() && !value.contains('|') && !value.contains('\0')
}

fn required<'a>(records: &HashMap<&str, &'a str>, key: &str) -> Result<&'a str, String> {
    records
        .get(key)
        .copied()
        .ok_or_else(|| format!("missing {key}"))
}

fn parse_breach(
    lines: &[&str],
    connections: &HashMap<&str, usize>,
    river_reaches: &HashSet<(&str, &str)>,
) -> Result<Breach, String> {
    let mut records = HashMap::new();
    for (key, value) in lines.iter().filter_map(|line| line.split_once('=')) {
        let key = key.trim();
        if records.insert(key, value.trim()).is_some() {
            return Err(format!("duplicate breach field {key}"));
        }
    }
    let location = fields(required(&records, "Breach Loc")?);
    let [river, reach, station, enabled, name] = location.as_slice() else {
        return Err("invalid Breach Loc field count".into());
    };
    let enabled = boolean(enabled)?;
    let (location, resolved_connection) = if !name.is_empty() {
        if !metadata_component(name) || [river, reach, station].iter().any(|v| !v.is_empty()) {
            return Err("ambiguous breach connection location".into());
        }
        let matches = connections.get(name).copied().unwrap_or(0);
        if matches > 1 && enabled {
            return Err(format!("multiple geometry connections named {name}"));
        }
        (BreachLocation::Connection((*name).into()), matches == 1)
    } else {
        if ![river, reach, station]
            .iter()
            .all(|v| metadata_component(v))
        {
            return Err("incomplete breach river station location".into());
        }
        if enabled && river_reaches.contains(&(*river, *reach)) {
            return Err(format!(
                "active river-station breach binding is unsupported: {river}/{reach}/{station}"
            ));
        }
        (
            BreachLocation::RiverStation {
                river: (*river).into(),
                reach: (*reach).into(),
                station: (*station).into(),
            },
            false,
        )
    };

    let method = required(&records, "Breach Method")?
        .parse()
        .map_err(|_| "invalid Breach Method")?;
    let geometry = fields(required(&records, "Breach Geom")?);
    if !(9..=10).contains(&geometry.len()) {
        return Err("invalid Breach Geom field count".into());
    }
    let geometry = BreachGeometry {
        center_station: finite(geometry[0], "center station")?,
        bottom_width: finite(geometry[1], "bottom width")?,
        bottom_elevation: finite(geometry[2], "bottom elevation")?,
        left_slope: finite(geometry[3], "left slope")?,
        right_slope: finite(geometry[4], "right slope")?,
        piping: boolean(geometry[5])?,
        piping_coefficient: finite(geometry[6], "piping coefficient")?,
        piping_elevation: optional(geometry.get(7), "piping elevation")?,
        formation_hours: finite(geometry[8], "formation hours")?,
        weir_coefficient: optional(geometry.get(9), "weir coefficient")?,
    };

    let start = fields(required(&records, "Breach Start")?);
    let trigger_stage = optional(start.get(1), "trigger stage")?;
    let supported_stage_trigger = start
        == [
            "True",
            start.get(1).copied().unwrap_or(""),
            "",
            "",
            "False",
            "",
            "",
            "0",
        ]
        && trigger_stage.is_some();

    let count = required(&records, "Breach Progression")?
        .parse::<usize>()
        .map_err(|_| "invalid Breach Progression count")?;
    let start_index = lines
        .iter()
        .position(|line| line.starts_with("Breach Progression="))
        .ok_or("missing Breach Progression table")?;
    let samples = lines[start_index + 1..]
        .iter()
        .take_while(|line| !line.contains('=') && !line.trim().is_empty())
        .map(|line| progression_row(line))
        .collect::<Result<Vec<_>, _>>()?
        .into_iter()
        .flatten()
        .collect::<Vec<_>>();
    if count.checked_mul(2) != Some(samples.len()) {
        return Err("Breach Progression count differs from table".into());
    }
    let progression = samples
        .as_chunks::<2>()
        .0
        .iter()
        .map(|x| (x[0], x[1]))
        .collect();
    let supported_growth = records.get("Breach Use User Defined Growth Ratio") == Some(&"-1")
        && records.get("Breach User Defined Growth Ratio") == Some(&"1")
        && records.get("Mass Wasting Options") == Some(&"0");

    Ok(Breach {
        location,
        enabled,
        resolved_connection,
        method,
        geometry,
        trigger_stage,
        progression,
        source_records: lines.iter().map(|line| (*line).into()).collect(),
        supported_stage_trigger,
        supported_growth,
    })
}

fn breach_block_end(lines: &[&str], start: usize) -> usize {
    let mut table = false;
    for (i, line) in lines.iter().enumerate().skip(start + 1) {
        if let Some((key, _)) = line.split_once('=') {
            let key = key.trim();
            if key == "Breach Loc"
                || !(key.starts_with("Breach ")
                    || key.starts_with("DLBreach ")
                    || key.starts_with("Simplified Physical Breach ")
                    || key.starts_with("Mass Wasting ")
                    || matches!(key, "Starting Notch Depth" | "Initial Piping Diameter"))
            {
                return i;
            }
            table = matches!(
                key,
                "Breach Progression"
                    | "Simplified Physical Breach Downcutting"
                    | "Simplified Physical Breach Widening"
            );
        } else if !table || line.trim().is_empty() {
            return i;
        }
    }
    lines.len()
}

/// Parse authored breach blocks in plan order and resolve exact SA/2D names.
pub fn parse_breaches(plan: &str, geometry: &str) -> Result<Vec<Breach>, String> {
    let mut connections = HashMap::new();
    let mut river_reaches = HashSet::new();
    for line in geometry.lines() {
        if let Some(connection) = line.strip_prefix("Connection=") {
            let name = connection.split(',').next().unwrap_or_default().trim();
            *connections.entry(name).or_insert(0) += 1;
        }
        if let Some(reach) = line.strip_prefix("River Reach=")
            && let Some((river, reach)) = reach.split_once(',')
        {
            river_reaches.insert((river.trim(), reach.trim()));
        }
    }
    let lines: Vec<_> = plan.lines().collect();
    lines
        .iter()
        .enumerate()
        .filter_map(|(index, line)| line.starts_with("Breach Loc=").then_some(index))
        .map(|start| {
            let end = breach_block_end(&lines, start);
            parse_breach(&lines[start..end], &connections, &river_reaches)
                .map_err(|error| format!("plan line {}: {error}", start + 1))
        })
        .collect()
}
fn write_columns(output: &mut String, columns: &[&str]) -> Result<(), String> {
    use std::fmt::Write;
    for column in columns {
        if column.len() > 8 || !column.is_ascii() || column.contains(['\r', '\n']) {
            return Err(format!(
                "breach value exceeds the 8-character field: {column:?}"
            ));
        }
        write!(output, "{column:>8}").map_err(|_| "could not write breach columns")?;
    }
    output.push_str("\r\n");
    Ok(())
}

fn number(value: f32) -> String {
    let raw = value.to_string();
    if let Some(fraction) = raw.strip_prefix("0.") {
        format!(".{fraction}")
    } else if let Some(fraction) = raw.strip_prefix("-0.") {
        format!("-.{fraction}")
    } else {
        raw
    }
}

/// Encode the 7.0.1 boundary section for the observed active SA/2D profile.
///
/// Use compiled boundary node IDs from geometry bindings. A text geometry
/// connection's ordinal is required neither by the API nor by the format.
pub fn encode_boundary_breach_section(
    breaches: &[Breach],
    connection_ids: &[(&str, u32)],
) -> Result<Vec<u8>, String> {
    let active: Vec<_> = breaches
        .iter()
        .filter(|b| b.enabled && b.resolved_connection)
        .collect();
    let mut output = String::from("Breach Data\r\n");
    write_columns(&mut output, &[&active.len().to_string()])?;
    let mut ids = HashSet::new();
    for breach in active {
        let BreachLocation::Connection(name) = &breach.location else {
            return Err("invalid resolved breach location".into());
        };
        let mut matches = connection_ids.iter().filter(|(n, _)| *n == name);
        let Some((_, id)) = matches.next() else {
            return Err(format!("missing compiled boundary node ID for {name}"));
        };
        if *id == 0 || matches.next().is_some() || !ids.insert(*id) {
            return Err(format!(
                "invalid or ambiguous compiled boundary node ID for {name}"
            ));
        }
        let g = &breach.geometry;
        let (Some(weir), Some(piping_elevation), Some(trigger)) =
            (g.weir_coefficient, g.piping_elevation, breach.trigger_stage)
        else {
            return Err(format!(
                "incomplete active breach geometry or start trigger for {name}"
            ));
        };
        if breach.method != 0
            || !g.piping
            || !breach.supported_stage_trigger
            || !breach.supported_growth
            || breach.progression.is_empty()
        {
            return Err(format!(
                "unsupported active 7.0.1 boundary breach profile for {name}"
            ));
        }
        write_columns(
            &mut output,
            &[
                &id.to_string(),
                &number(g.center_station),
                &number(g.piping_coefficient),
                "T",
                "F",
                "",
                "",
                "",
                &number(weir),
                "0",
                "T",
                "T",
                "",
                "0",
            ],
        )?;
        write_columns(
            &mut output,
            &[
                &number(g.bottom_width),
                &number(g.bottom_elevation),
                "",
                &number(g.left_slope),
                &number(g.right_slope),
                "T",
                "T",
                "1",
            ],
        )?;
        write_columns(
            &mut output,
            &[
                &number(trigger),
                "0.",
                &number(g.formation_hours),
                &number(piping_elevation),
                "T",
                "F",
                "F",
                "",
                "",
                "F",
                "F",
            ],
        )?;
        write_columns(&mut output, &[&breach.progression.len().to_string()])?;
        for row in breach.progression.chunks(5) {
            let fields: Vec<_> = row
                .iter()
                .flat_map(|&(x, y)| [number(x), number(y)])
                .collect();
            let columns: Vec<_> = fields.iter().map(String::as_str).collect();
            write_columns(&mut output, &columns)?;
        }
    }
    Ok(output.into_bytes())
}

const GATE_SECTION: &str = "Number of Gate Groups and Internal Boundaries with Gates";

/// Encode no gates or one aligned inline SA/2D gate series as observed in 7.0.1.
///
/// The duration must describe the same simulation window used to compile the
/// plan HDF. The caller supplies the compiled boundary node ID for the gate's
/// named connection.
pub fn encode_boundary_gate_section(
    unsteady: &str,
    duration_hours: u32,
    connection_ids: &[(&str, u32)],
) -> Result<Vec<u8>, String> {
    let lines: Vec<_> = unsteady.lines().collect();
    let mut gate_headers = lines
        .iter()
        .enumerate()
        .filter_map(|(i, line)| line.starts_with("Gate Name=").then_some(i));
    let mut output = format!("{GATE_SECTION}\r\n");
    let Some(header) = gate_headers.next() else {
        write_columns(&mut output, &["0", "0", "0", "0"])?;
        return Ok(output.into_bytes());
    };
    if gate_headers.next().is_some() {
        return Err("only one inline SA/2D gate series is supported".into());
    }
    let boundary = lines[..header]
        .iter()
        .rev()
        .find_map(|line| line.strip_prefix("Boundary Location="))
        .ok_or("missing gate Boundary Location")?;
    let parts = fields(boundary);
    let name = parts.get(4).copied().unwrap_or_default();
    if !metadata_component(name)
        || name.len() > 16
        || parts
            .iter()
            .enumerate()
            .any(|(i, item)| i != 4 && !item.is_empty())
    {
        return Err("unsupported gate Boundary Location".into());
    }
    let mut matches = connection_ids
        .iter()
        .filter(|(candidate, _)| *candidate == name);
    let Some((_, id)) = matches.next() else {
        return Err(format!(
            "missing compiled boundary node ID for gate at {name}"
        ));
    };
    if *id == 0 || matches.next().is_some() {
        return Err(format!(
            "invalid or ambiguous compiled boundary node ID for gate at {name}"
        ));
    }
    let block = &lines[header..];
    let block_end = block
        .iter()
        .position(|line| line.starts_with("Boundary Location="))
        .unwrap_or(block.len());
    let block = &block[..block_end];
    let opening_header = block
        .iter()
        .position(|line| line.starts_with("Gate Openings="))
        .ok_or("missing Gate Openings")?;
    let mut records = HashMap::new();
    for (key, value) in block.iter().filter_map(|line| line.split_once('=')) {
        let key = key.trim();
        if key.starts_with("Gate ") && records.insert(key, value.trim()).is_some() {
            return Err(format!("duplicate gate field {key}"));
        }
    }
    let gate = required(&records, "Gate Name")?;
    if !metadata_component(gate) || gate.len() > 12 {
        return Err("unsupported gate name encoding or width".into());
    }
    if required(&records, "Gate Use DSS")? != "False"
        || required(&records, "Gate Use Fixed Start Time")? != "False"
    {
        return Err("DSS and fixed-start gate opening series are unsupported".into());
    }
    let interval_hours = required(&records, "Gate Time Interval")?
        .strip_suffix("HOUR")
        .and_then(|value| value.parse::<u32>().ok())
        .filter(|value| *value > 0)
        .ok_or("gate openings require a positive whole-hour interval")?;
    if !duration_hours.is_multiple_of(interval_hours) {
        return Err("gate opening interval does not align with the simulation window".into());
    }
    let available = required(&records, "Gate Openings")?
        .parse::<usize>()
        .map_err(|_| "invalid Gate Openings count")?;
    let mut values = Vec::new();
    for line in &block[opening_header + 1..] {
        if line.contains('=') || line.trim().is_empty() {
            break;
        }
        values.extend(progression_row(line)?);
    }
    if values.len() != available {
        return Err("Gate Openings count differs from table".into());
    }
    let count = (duration_hours / interval_hours) as usize + 1;
    if count > available {
        return Err("gate opening source does not cover the simulation window".into());
    }
    let count_text = count.to_string();
    write_columns(&mut output, &["1", &count_text, "1", "0"])?;
    output.push_str(&format!(
        "Time Series of Gate Opening Data for:{name:<16}\r\n"
    ));
    write_columns(&mut output, &[&id.to_string(), "1", "T", "F", "F"])?;
    output.push_str(&format!("Gate:{gate:<12}\r\n"));
    write_columns(&mut output, &[&count_text])?;
    for (row, openings) in values[..count].chunks(5).enumerate() {
        let fields: Vec<_> = openings
            .iter()
            .enumerate()
            .flat_map(|(column, &opening)| {
                [
                    ((row * 5 + column) * interval_hours as usize).to_string(),
                    number(opening),
                ]
            })
            .collect();
        let columns: Vec<_> = fields.iter().map(String::as_str).collect();
        write_columns(&mut output, &columns)?;
    }
    Ok(output.into_bytes())
}
