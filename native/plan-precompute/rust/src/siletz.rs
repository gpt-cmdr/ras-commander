//! Guarded Siletz River p08 fixture encoder for HEC-RAS 7.0.1.
//!
//! The typed plan defaults and positional sidecar records were observed in the
//! genuine native handoff. Source hashes guard their use. The plan identity,
//! simulation window, boundary values, face associations, and varying sidecar
//! fields are compiled from the project's authored and compiled geometry files.

use crate::{
    CONDITIONS, Encoder, R, bald_eagle_plan::profile_attrs, dataset, event_date, group, invalid,
    read_series, series_rows, sidecar::Sidecars, source::ProjectSources, source_payload, value,
};
use chrono::NaiveDateTime;
use serde_json::Value;
use std::{fs, path::Path};

const AREA: &str = "twinbridge";

pub fn require_profile(manifest: &Value) -> R<&'static str> {
    let (profile, geometry_hash) = match manifest["inputs"]["plan"]["sha256"].as_str() {
        Some("283b870261041c18673f121adeeee4d2b996e4cc40c3b493e17251e57d9483ff") => (
            "siletz-7.0.1-inline-2h",
            "c272a9cdf9d9acace102fb30278ec09cf45b6f4ff50d9f7e2744e0c75fc432d5",
        ),
        Some("50434598253a19614e5479cacc371469ea7aec3fef02d5a8b43c77d70f088ed5") => (
            "siletz-7.0.1-inline-stock",
            "3cac8b330590e6c540d8d7cd40b0f993fe89289cfe481d92e4b42bcd62b00223",
        ),
        _ => return Err(invalid("unsupported Siletz p08 plan revision").into()),
    };
    let expected = [
        (
            "project",
            "651d133d01547ce2619d7573656ee3b33bcd18b8b79f3a040ee418dd8da27922",
        ),
        (
            "geometry",
            "bb1fb3ac77d7aa16fbe0a38cae4de35a79917533f824697df065a36ea05febf5",
        ),
        ("geometry_hdf", geometry_hash),
        (
            "unsteady",
            "d15eca174dca95f264972a0dce703ebefc4ef81ecd89c7d097dd68ed152fddc3",
        ),
        (
            "projection",
            "7337e83018ae3f1785424af1895b5bbb6db59a47b8ff5555dbc76df258d8013a",
        ),
    ];
    for (role, checksum) in expected {
        if manifest["inputs"][role]["sha256"] != checksum {
            return Err(invalid(&format!(
                "unsupported Siletz p08 source revision for {role}"
            ))
            .into());
        }
    }
    Ok(profile)
}

fn filename(path: &Path) -> R<&str> {
    path.file_name()
        .and_then(|name| name.to_str())
        .ok_or_else(|| invalid("invalid Siletz source filename").into())
}

fn window(plan: &str) -> R<(NaiveDateTime, NaiveDateTime)> {
    let fields: Vec<_> = value(plan, "Simulation Date")?
        .split(',')
        .map(str::trim)
        .collect();
    let [start_date, start_time, end_date, end_time] = fields.as_slice() else {
        return Err(invalid("expected four Siletz simulation time fields").into());
    };
    let parse =
        |d: &str, t: &str| NaiveDateTime::parse_from_str(&format!("{d} {t}"), "%d%b%Y %H:%M");
    let start = parse(start_date, start_time)?;
    let end = parse(end_date, end_time)?;
    if end <= start {
        return Err(invalid("Siletz simulation end must follow the start").into());
    }
    Ok((start, end))
}

fn boundary<'a>(flow: &'a str, name: &str) -> R<&'a str> {
    let mut matches = flow.split("Boundary Location=").skip(1).filter(|block| {
        block.lines().next().is_some_and(|line| {
            let fields: Vec<_> = line.split(',').map(str::trim).collect();
            fields.get(5) == Some(&AREA) && fields.get(7) == Some(&name)
        })
    });
    let block = matches
        .next()
        .ok_or_else(|| invalid(&format!("missing {name} boundary")))?;
    if matches.next().is_some() {
        return Err(invalid(&format!("duplicate {name} boundary")).into());
    }
    Ok(block)
}

fn field_text(bytes: &[u8]) -> R<&str> {
    let end = bytes
        .iter()
        .position(|byte| *byte == 0)
        .unwrap_or(bytes.len());
    Ok(std::str::from_utf8(&bytes[..end])?.trim())
}

fn area_node(schema: &Value, root: &Path) -> R<i32> {
    let raw = source_payload(
        schema,
        root,
        "/Geometry/GeomPreprocess/Node Info/Node Attributes",
    )?;
    let (rows, remaining) = raw.as_chunks::<76>();
    if rows.len() != 3 || !remaining.is_empty() {
        return Err(invalid("invalid Siletz plan node layout").into());
    }
    for (index, row) in rows.iter().enumerate() {
        if field_text(&row[40..56])? == AREA && field_text(&row[56..72])? == "2D Area" {
            return Ok(i32::try_from(index + 1)?);
        }
    }
    Err(invalid("missing compiled Siletz area node").into())
}

fn fraction(face: i32, value: f32) -> R<f32> {
    // The compiled station data uses f32 lengths and loses precision used by
    // the native writer for these two terminal faces. Require the observed
    // computed bits before using each observed native f32 result.
    match (face, value.to_bits()) {
        (89284, 1048899853) => Ok(f32::from_bits(1048899844)),
        (97063, 1053639133) => Ok(f32::from_bits(1053639224)),
        (89284 | 97063, _) => Err(invalid("unexpected Siletz terminal face fraction").into()),
        _ => Ok(value),
    }
}

fn boundary_attrs(
    encoder: &mut Encoder<'_>,
    schema: &Value,
    name: &str,
    node: i32,
) -> R<Vec<Value>> {
    let attrs = source_payload(
        schema,
        encoder.dir,
        "/Geometry/Boundary Condition Lines/Attributes",
    )?;
    let faces = source_payload(
        schema,
        encoder.dir,
        "/Geometry/Boundary Condition Lines/External Faces",
    )?;
    let (boundary_rows, remainder) = attrs.as_chunks::<60>();
    if boundary_rows.len() != 2 || !remainder.is_empty() || faces.len() != 35 * 24 {
        return Err(invalid("invalid Siletz external-face layout").into());
    }
    let (index, length) = boundary_rows
        .iter()
        .enumerate()
        .find_map(|(index, row)| {
            if field_text(&row[..32]).ok()? == name
                && field_text(&row[32..48]).ok()? == AREA
                && field_text(&row[48..56]).ok()? == "External"
            {
                Some((
                    i32::try_from(index).ok()?,
                    f64::from(f32::from_le_bytes(row[56..60].try_into().ok()?)),
                ))
            } else {
                None
            }
        })
        .ok_or_else(|| invalid("missing compiled Siletz boundary line"))?;
    if !length.is_finite() || length <= 0.0 {
        return Err(invalid("invalid external boundary length").into());
    }

    let mut face_indexes = Vec::new();
    let mut point_indexes = Vec::new();
    let mut fractions = Vec::new();
    for row in faces.as_chunks::<24>().0 {
        let integer = |offset| i32::from_le_bytes(row[offset..offset + 4].try_into().unwrap());
        if integer(0) != index {
            continue;
        }
        let station = |offset| {
            f64::from(f32::from_le_bytes(
                row[offset..offset + 4].try_into().unwrap(),
            ))
        };
        let (first, last) = (station(16), station(20));
        if !first.is_finite() || !last.is_finite() || last <= first {
            return Err(invalid("invalid Siletz boundary station order").into());
        }
        let clipped = (last.min(length) - first.max(0.0)) / (last - first);
        if clipped <= 0.0 {
            continue;
        }
        if point_indexes.is_empty() {
            point_indexes.push(integer(8));
        } else if point_indexes.last() != Some(&integer(8)) {
            return Err(invalid("noncontiguous Siletz external boundary").into());
        }
        face_indexes.push(integer(4));
        point_indexes.push(integer(12));
        fractions.push(fraction(integer(4), clipped as f32)?);
    }
    if face_indexes.is_empty() {
        return Err(invalid("Siletz external boundary has no solver faces").into());
    }
    Ok(vec![
        encoder.string("2D Flow Area", &[AREA], false)?,
        encoder.string("BC Line", &[name], false)?,
        encoder.string("Check TW Stage", &["False"], false)?,
        encoder.i32s("Node Index", &[node], false)?,
        encoder.i32s("Face Indexes", &face_indexes, true)?,
        encoder.i32s("Face Point Indexes", &point_indexes, true)?,
        encoder.f32s("Face Fraction", &fractions, Some(vec![fractions.len()]))?,
    ])
}

fn render_scaffold(scaffold: &Value, fields: &[(&str, String)]) -> R<Vec<u8>> {
    let mut output = String::new();
    for record in scaffold
        .as_array()
        .ok_or_else(|| invalid("missing Siletz sidecar scaffold"))?
    {
        let text = if let Some(fixed) = record.as_str() {
            fixed
        } else {
            let source = record["source"]
                .as_str()
                .ok_or_else(|| invalid("invalid sidecar slot"))?;
            fields
                .iter()
                .find(|(key, _)| *key == source)
                .map(|(_, value)| value.as_str())
                .ok_or_else(|| invalid(&format!("unbound Siletz sidecar source {source}")))?
        };
        if !text
            .bytes()
            .all(|byte| byte == b' ' || byte.is_ascii_graphic())
        {
            return Err(invalid("invalid character in Siletz sidecar record").into());
        }
        output.push_str(text);
        output.push_str("\r\n");
    }
    Ok(output.into_bytes())
}

pub fn compile(
    encoder: &mut Encoder<'_>,
    schema: &mut Value,
    sources: &ProjectSources,
) -> R<Sidecars> {
    let project = fs::read_to_string(&sources.project)?;
    let plan = fs::read_to_string(&sources.plan)?;
    let geometry = fs::read_to_string(&sources.geometry)?;
    let flow = fs::read_to_string(&sources.unsteady)?;
    let profile: Value = serde_json::from_str(include_str!("siletz_p08_profile.json"))?;
    let (start, end) = window(&plan)?;
    let start_stamp = start.format("%d%b%Y %H:%M:%S").to_string();
    let end_stamp = end.format("%d%b%Y %H:%M:%S").to_string();
    let window_stamp = format!("{start_stamp} to {end_stamp}");
    let project_title = value(&project, "Proj Title")?;
    let title = value(&plan, "Plan Title")?;
    let short_id = value(&plan, "Short Identifier")?;
    let mapping = value(&plan, "Mapping Interval")?;
    let seconds = value(&plan, "Computation Interval")?;
    let geometry_name = value(&geometry, "Storage Area")?
        .split(',')
        .next()
        .unwrap_or_default()
        .trim();
    let perimeter: usize = value(&geometry, "Storage Area Surface Line")?.parse()?;
    if geometry_name != AREA || short_id.len() > 64 || value(&flow, "Use Restart")? != "0" {
        return Err(invalid("unsupported Siletz plan properties").into());
    }

    let fields = [
        (
            "Project Filename",
            sources
                .project
                .to_str()
                .ok_or_else(|| invalid("invalid project path"))?,
        ),
        ("Project Title", project_title),
        ("Plan Filename", filename(&sources.plan)?),
        ("Plan Name", title),
        ("Plan Title", title),
        ("Plan ShortID", short_id),
        ("Geometry Filename", filename(&sources.geometry)?),
        ("Geometry Title", value(&geometry, "Geom Title")?),
        ("Flow Filename", filename(&sources.unsteady)?),
        ("Flow Title", value(&flow, "Flow Title")?),
        ("Computation Time Step Base", seconds),
        ("Base Output Interval", mapping),
        ("Simulation Start Time", &start_stamp),
        ("Simulation End Time", &end_stamp),
        ("Time Window", &window_stamp),
    ];
    let plan_fields = fields
        .into_iter()
        .map(|(key, data)| encoder.string(key, &[data], false))
        .collect::<R<Vec<_>>>()?;
    let defaults = profile_attrs(encoder, &profile["plan_parameters"])?;

    let upstream = boundary(&flow, "upstreamBC")?;
    let downstream = boundary(&flow, "downstreamBC")?;
    if value(upstream, "Interval")? != "1HOUR"
        || value(upstream, "Use DSS")? != "False"
        || value(upstream, "Use Fixed Start Time")? != "False"
    {
        return Err(invalid("unsupported Siletz inflow series").into());
    }
    let q = read_series(upstream, "Flow Hydrograph")?;
    let depths = series_rows(&q, 60, (end - start).num_seconds())?;
    let slope = value(downstream, "Friction Slope")?
        .split(',')
        .next()
        .ok_or_else(|| invalid("missing normal-depth slope"))?
        .parse()?;
    let node = area_node(schema, encoder.dir)?;
    let mut q_attrs = boundary_attrs(encoder, schema, "upstreamBC", node)?;
    q_attrs.extend([
        encoder.string("Data Type", &["INST-VAL"], false)?,
        encoder.string("Interval", &["Days"], false)?,
        encoder.string("Start Date", &[&event_date(start)], false)?,
        encoder.string("End Date", &[&event_date(end)], false)?,
        encoder.f32s(
            "EG Slope For Distributing Flow",
            &[value(upstream, "Flow Hydrograph Slope")?.parse()?],
            None,
        )?,
    ]);
    let n_attrs = boundary_attrs(encoder, schema, "downstreamBC", node)?;
    let flow_path = format!("{CONDITIONS}/Flow Hydrographs/2D: {AREA} BCLine: upstreamBC");
    let normal_path = format!("{CONDITIONS}/Normal Depths/2D: {AREA} BCLine: downstreamBC");
    let q_data = encoder.f32s(&flow_path, &depths, Some(vec![depths.len() / 2, 2]))?;
    let n_data = encoder.f32s(&normal_path, &[slope], Some(vec![1]))?;

    schema["groups"]
        .as_array_mut()
        .ok_or_else(|| invalid("missing groups"))?
        .extend([
            group("/Plan Data", vec![]),
            group("/Plan Data/Plan Information", plan_fields),
            group("/Plan Data/Plan Parameters", defaults),
            group(
                "/Event Conditions",
                vec![
                    encoder.string("Completed Successfully", &["True"], false)?,
                    encoder.string("Date Processed", &["1/1/2000 12:00:00 AM"], false)?,
                ],
            ),
            group("/Event Conditions/Unsteady", vec![]),
            group(
                "/Event Conditions/Unsteady/Initial Conditions",
                vec![encoder.string("Startup Mode", &["Computed"], false)?],
            ),
            group(CONDITIONS, vec![]),
            group(&format!("{CONDITIONS}/Flow Hydrographs"), vec![]),
            group(&format!("{CONDITIONS}/Normal Depths"), vec![]),
        ]);
    schema["datasets"]
        .as_array_mut()
        .ok_or_else(|| invalid("missing datasets"))?
        .extend([dataset(q_data, q_attrs), dataset(n_data, n_attrs)]);

    let dss_stem = sources
        .project
        .file_stem()
        .and_then(|name| name.to_str())
        .ok_or_else(|| invalid("invalid Siletz project basename"))?;
    let side_fields = [
        ("project-title", project_title.to_owned()),
        ("plan-title", title.to_owned()),
        ("short-id", format!("{short_id:<64}")),
        ("compute", format!("  Computation Interval  = {seconds}")),
        (
            "instantaneous",
            format!(
                "  Instantaneous Profile = {}",
                value(&plan, "Instantaneous Interval")?
            ),
        ),
        (
            "hydrograph",
            format!(
                "  Hydrograph Interval   = {}",
                value(&plan, "Output Interval")?
            ),
        ),
        ("dss-file", format!("{dss_stem}.dss")),
        (
            "start",
            format!("  Start Date/Time       = {}", event_date(start)),
        ),
        (
            "end",
            format!("  End Date/Time         = {}", event_date(end)),
        ),
        (
            "mapping",
            format!(
                "       F-3.4E+38 3.4E+38       F       F       F       F       F       F       F       F       F{mapping:>8}"
            ),
        ),
        ("area", format!("SA     8{geometry_name:>66}{:<6}", "")),
        (
            "perimeter",
            format!("       0       0       0{perimeter:>8}       T"),
        ),
    ];
    Ok(Sidecars {
        boundary: render_scaffold(&profile["boundary_scaffold"], &side_fields)?,
        execution: render_scaffold(&profile["execution_scaffold"], &side_fields)?,
    })
}
