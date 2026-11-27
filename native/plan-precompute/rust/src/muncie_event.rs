//! Source-driven unsteady boundary records for Muncie p03/g02 and p04/g04.
//!
//! The plan and sidecar encoders own lateral-breach and reach solver records.
//! This module emits only the 1D hydraulic boundaries and startup group.

use crate::{
    CONDITIONS, Encoder, R, dataset, event_date,
    geometry_source::{compound, trim_field},
    group, invalid, read_series, series_rows,
    source::ProjectSources,
};
use chrono::NaiveDateTime;
use hdf5_reader::{Dataset, Hdf5File};
use serde_json::Value;
use std::fs;

const XS: &str = "/Geometry/Cross Sections";
const NODES: &str = "/Geometry/GeomPreprocess/Node Info/Node Attributes";
const F64: &str = "030011203f000800000000004000340b0034ff030000";

#[derive(Clone, Copy)]
struct Location<'a> {
    river: &'a str,
    reach: &'a str,
    station: &'a str,
}

struct BoundaryBlock<'a> {
    location: Location<'a>,
    text: &'a str,
}

fn setting<'a>(text: &'a str, name: &str) -> R<Option<&'a str>> {
    let mut values = text.lines().filter_map(|line| {
        let (key, value) = line.split_once('=')?;
        (key == name).then_some(value.trim())
    });
    let value = values.next();
    if values.next().is_some() {
        return Err(invalid(&format!("duplicate Muncie boundary setting {name}")).into());
    }
    Ok(value)
}

fn required<'a>(text: &'a str, name: &str) -> R<&'a str> {
    setting(text, name)?
        .ok_or_else(|| invalid(&format!("missing Muncie boundary setting {name}")).into())
}

fn parse_blocks(text: &str) -> R<[BoundaryBlock<'_>; 2]> {
    let mut blocks = Vec::new();
    for block in text.split("\nBoundary Location=").skip(1) {
        let (location, contents) = block
            .split_once('\n')
            .ok_or_else(|| invalid("Muncie boundary block has no settings"))?;
        let parts: Vec<_> = location.trim_end().split(',').map(str::trim).collect();
        let [river, reach, station, rest @ ..] = parts.as_slice() else {
            return Err(invalid("incomplete Muncie boundary location").into());
        };
        if rest.iter().any(|item| !item.is_empty())
            || *river != "White"
            || *reach != "Muncie"
            || !matches!(*station, "15696.24" | "237.6455")
        {
            return Err(invalid("unsupported Muncie boundary location").into());
        }
        let station = *station;
        blocks.push(BoundaryBlock {
            location: Location {
                river,
                reach,
                station,
            },
            text: contents,
        });
    }
    let exactly_two = || invalid("expected one Muncie inflow followed by one outlet");
    let [inflow, outlet]: [BoundaryBlock<'_>; 2] = blocks.try_into().map_err(|_| exactly_two())?;
    if inflow.location.station != "15696.24" || outlet.location.station != "237.6455" {
        return Err(exactly_two().into());
    }
    Ok([inflow, outlet])
}

fn find_xs(data: &Dataset, location: Location<'_>, station_field: &str) -> R<usize> {
    let (size, river, river_width) = compound(data, "River")?;
    let (_, reach, reach_width) = compound(data, "Reach")?;
    let (_, station, station_width) = compound(data, station_field)?;
    let kind = if station_field == "Station" {
        let (_, offset, width) = compound(data, "Type")?;
        Some((offset, width))
    } else {
        None
    };
    let raw = data.read_raw_bytes()?;
    if size == 0 || !raw.len().is_multiple_of(size) {
        return Err(invalid("invalid Muncie geometry record width").into());
    }
    let mut found = None;
    for (index, row) in raw.chunks_exact(size).enumerate() {
        if trim_field(&row[river..river + river_width])? != location.river
            || trim_field(&row[reach..reach + reach_width])? != location.reach
            || trim_field(&row[station..station + station_width])? != location.station
        {
            continue;
        }
        if let Some((offset, width)) = kind
            && trim_field(&row[offset..offset + width])? != "Cross Section"
        {
            continue;
        }
        if found.replace(index).is_some() {
            return Err(invalid("Muncie cross-section reference is ambiguous").into());
        }
    }
    found.ok_or_else(|| invalid("Muncie cross-section reference did not resolve").into())
}

fn coordinates(file: &Hdf5File, encoder: &mut Encoder<'_>, location: Location<'_>) -> R<Value> {
    let xs = file.dataset(&format!("{XS}/Attributes"))?;
    let index = find_xs(&xs, location, "RS")?;
    let info = file.dataset(&format!("{XS}/Polyline Info"))?;
    let parts = file.dataset(&format!("{XS}/Polyline Parts"))?;
    let points = file.dataset(&format!("{XS}/Polyline Points"))?;
    if !matches!((xs.shape(), info.shape()), ([rows], [count, 4]) if count == rows)
        || !matches!(parts.shape(), [_, 2])
        || !matches!(points.shape(), [_, 2])
    {
        return Err(invalid("unexpected Muncie cross-section polyline layout").into());
    }
    let info = info.read_array::<i32>()?;
    let parts = parts.read_array::<i32>()?;
    let points = points.read_array::<f64>()?;
    let offset = usize::try_from(info[[index, 0]])?;
    let count = usize::try_from(info[[index, 1]])?;
    let part = usize::try_from(info[[index, 2]])?;
    let end = offset
        .checked_add(count)
        .ok_or_else(|| invalid("Muncie coordinate index overflow"))?;
    if count < 2
        || info[[index, 3]] != 1
        || part >= parts.shape()[0]
        || parts[[part, 0]] != 0
        || parts[[part, 1]] != info[[index, 1]]
        || end > points.shape()[0]
    {
        return Err(invalid("invalid Muncie cross-section polyline extent").into());
    }
    let mut raw = Vec::with_capacity(count * 16);
    for i in offset..end {
        for axis in 0..2 {
            let coordinate = points[[i, axis]];
            if !coordinate.is_finite() {
                return Err(invalid("nonfinite Muncie cross-section coordinate").into());
            }
            raw.extend_from_slice(&coordinate.to_le_bytes());
        }
    }
    encoder.data("Coordinates", Some(vec![count, 2]), F64, 8, &raw)
}

fn binding(file: &Hdf5File, encoder: &mut Encoder<'_>, location: Location<'_>) -> R<Vec<Value>> {
    let nodes = file.dataset(NODES)?;
    let id = i32::try_from(find_xs(&nodes, location, "Station")? + 1)?;
    Ok(vec![
        encoder.string("River", &[location.river], false)?,
        encoder.string("Reach", &[location.reach], false)?,
        encoder.string("RS", &[location.station], false)?,
        encoder.i32s("Node Index", &[id], false)?,
        coordinates(file, encoder, location)?,
    ])
}

fn boundary_path(kind: &str, location: Location<'_>) -> String {
    format!(
        "{CONDITIONS}/{kind}/River: {}  Reach: {}  RS: {}",
        location.river, location.reach, location.station,
    )
}

/// Append source-driven Muncie unsteady event groups to a prepared geometry schema.
///
/// The caller owns the root Event Conditions completion metadata and version/
/// fixture identity guards for other solver artifacts.
pub fn append(
    encoder: &mut Encoder<'_>,
    schema: &mut Value,
    sources: &ProjectSources,
    start: NaiveDateTime,
    end: NaiveDateTime,
) -> R<()> {
    if !sources.english
        || sources.sediment_active
        || sources.project.file_name().and_then(|name| name.to_str()) != Some("Muncie.prj")
        || !matches!(
            (
                sources.plan_number.as_str(),
                sources.geometry_number.as_str()
            ),
            ("03", "02") | ("04", "04")
        )
        || (end - start).num_seconds() != 86_400
    {
        return Err(invalid("unsupported Muncie hydraulic event profile").into());
    }
    let unsteady = fs::read_to_string(&sources.unsteady)?;
    if required(&unsteady, "Use Restart")? != "0"
        || required(&unsteady, "Precipitation Mode")? != "Disable"
    {
        return Err(invalid("unsupported Muncie startup or precipitation input").into());
    }
    let [flow, normal] = parse_blocks(&unsteady)?;
    if required(flow.text, "Use DSS")? != "False"
        || required(flow.text, "Use Fixed Start Time")? != "False"
        || required(flow.text, "Interval")? != "1HOUR"
        || required(flow.text, "Stage Hydrograph TW Check")? != "0"
        || required(flow.text, "Is Critical Boundary")? != "False"
    {
        return Err(invalid("unsupported Muncie inflow settings").into());
    }
    required(flow.text, "Flow Hydrograph")?;
    let discharge = read_series(flow.text, "Flow Hydrograph")?;
    if discharge.iter().any(|value| !value.is_finite()) {
        return Err(invalid("nonfinite discharge in Muncie hydrograph").into());
    }
    let rows = series_rows(&discharge, 60, (end - start).num_seconds())?;
    let normal_value = required(normal.text, "Friction Slope")?;
    let (slope, flag) = normal_value
        .split_once(',')
        .ok_or_else(|| invalid("expected slope and flag for Muncie normal depth"))?;
    let slope: f32 = slope.trim().parse()?;
    if flag.trim() != "0" || !(slope.is_finite() && slope > 0.0) {
        return Err(invalid("unsupported Muncie normal-depth settings").into());
    }

    let file = Hdf5File::open(&sources.geometry_hdf)?;
    let mut attrs = binding(&file, encoder, flow.location)?;
    for (name, value) in [
        ("Data Type", "INST-VAL"),
        ("Interval", "Days"),
        ("Start Date", &event_date(start)),
        ("End Date", &event_date(end)),
    ] {
        attrs.push(encoder.string(name, &[value], false)?);
    }
    let hydrograph = encoder.f32s(
        &boundary_path("Flow Hydrographs", flow.location),
        &rows,
        Some(vec![rows.len() / 2, 2]),
    )?;
    let normal_attrs = binding(&file, encoder, normal.location)?;
    let outlet = encoder.f32s(
        &boundary_path("Normal Depths", normal.location),
        &[slope],
        Some(vec![1]),
    )?;
    let startup = encoder.string("Startup Mode", &["Computed"], false)?;
    schema["groups"]
        .as_array_mut()
        .ok_or_else(|| invalid("missing geometry groups"))?
        .extend([
            group("/Event Conditions/Unsteady", vec![]),
            group(
                "/Event Conditions/Unsteady/Initial Conditions",
                vec![startup],
            ),
            group(CONDITIONS, vec![]),
            group(&format!("{CONDITIONS}/Flow Hydrographs"), vec![]),
            group(&format!("{CONDITIONS}/Normal Depths"), vec![]),
        ]);
    schema["datasets"]
        .as_array_mut()
        .ok_or_else(|| invalid("missing geometry datasets"))?
        .extend([dataset(hydrograph, attrs), dataset(outlet, normal_attrs)]);
    Ok(())
}
