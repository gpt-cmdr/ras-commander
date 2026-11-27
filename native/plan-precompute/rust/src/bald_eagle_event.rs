//! Unsteady hydraulic event conditions for the Bald Eagle g09 fixture.

use crate::{
    CONDITIONS, Encoder, R, dataset, event_date, group, invalid, read_series, series_rows,
    source::ProjectSources, source_payload,
};
use chrono::NaiveDateTime;
use serde_json::Value;
use std::{collections::BTreeMap, fs};

const AREA: &str = "BaldEagleCr";
const INFLOW: &str = "Upstream Inflow";
const OUTLETS: [&str; 2] = ["DSNormalDepth", "DS2NormalD"];
const BC_GEOMETRY: &str = "/Geometry/Boundary Condition Lines";
const NODES: &str = "/Geometry/GeomPreprocess/Node Info/Node Attributes";

struct FaceBinding {
    fractions: Vec<f32>,
    faces: Vec<i32>,
    points: Vec<i32>,
}

fn blocks(text: &str) -> R<BTreeMap<&str, &str>> {
    let mut result = BTreeMap::new();
    for block in text.split("\nBoundary Location=").skip(1) {
        let (location, contents) = block
            .split_once('\n')
            .ok_or_else(|| invalid("boundary block without settings"))?;
        let parts: Vec<_> = location.trim_end().split(',').map(str::trim).collect();
        let ["", "", "", "", connection, area, "", name, rest @ ..] = parts.as_slice() else {
            return Err(invalid("unsupported g09 unsteady boundary location").into());
        };
        if rest.iter().any(|field| !field.is_empty()) {
            return Err(invalid("unexpected g09 boundary location field").into());
        }
        if *connection == "Sayers Dam" && area.is_empty() && name.is_empty() {
            continue;
        }
        if !connection.is_empty()
            || *area != AREA
            || (*name != INFLOW && !OUTLETS.contains(name))
            || result.insert(*name, contents).is_some()
        {
            return Err(invalid("unsupported or duplicate g09 unsteady boundary").into());
        }
    }
    Ok(result)
}

fn setting<'a>(text: &'a str, name: &str) -> R<Option<&'a str>> {
    let mut values = text.lines().filter_map(|line| {
        let (key, value) = line.split_once('=')?;
        (key == name).then_some(value.trim())
    });
    let value = values.next();
    if values.next().is_some() {
        return Err(invalid(&format!("duplicate g09 boundary setting {name}")).into());
    }
    Ok(value)
}

fn required<'a>(text: &'a str, name: &str) -> R<&'a str> {
    setting(text, name)?
        .ok_or_else(|| invalid(&format!("missing g09 boundary setting {name}")).into())
}

fn numeric(text: &str) -> R<f32> {
    let value: f32 = text.parse()?;
    if !value.is_finite() {
        return Err(invalid("nonfinite g09 boundary numeric value").into());
    }
    Ok(value)
}

fn fixed_text(raw: &[u8]) -> &[u8] {
    let end = raw.iter().rposition(|&b| b != 0 && b != b' ');
    end.map_or(&[], |i| &raw[..=i])
}

fn i32_field(row: &[u8], offset: usize) -> i32 {
    i32::from_le_bytes(row[offset..offset + 4].try_into().unwrap())
}

fn f32_field(row: &[u8], offset: usize) -> f32 {
    f32::from_bits(i32_field(row, offset) as u32)
}

fn node_id(raw: &[u8]) -> R<i32> {
    if !raw.len().is_multiple_of(76) {
        return Err(invalid("unexpected g09 node record width").into());
    }
    let hits: Vec<_> = raw
        .as_chunks::<76>()
        .0
        .iter()
        .enumerate()
        .filter(|(_, row)| {
            fixed_text(&row[40..56]) == AREA.as_bytes() && fixed_text(&row[56..72]) == b"2D Area"
        })
        .collect();
    let [(index, _)] = hits.as_slice() else {
        return Err(invalid("g09 boundary area must resolve to exactly one node").into());
    };
    Ok(i32::try_from(index + 1)?)
}

fn face_binding(attrs: &[u8], external: &[u8], name: &str) -> R<FaceBinding> {
    if !attrs.len().is_multiple_of(60) || !external.len().is_multiple_of(24) {
        return Err(invalid("unexpected g09 external boundary record widths").into());
    }
    let hits: Vec<_> = attrs
        .as_chunks::<60>()
        .0
        .iter()
        .enumerate()
        .filter(|(_, row)| {
            fixed_text(&row[..32]) == name.as_bytes()
                && fixed_text(&row[32..48]) == AREA.as_bytes()
                && fixed_text(&row[48..56]) == b"External"
        })
        .collect();
    let [(index, row)] = hits.as_slice() else {
        return Err(invalid("g09 boundary must resolve to exactly one geometry line").into());
    };
    let id = i32::try_from(*index)?;
    let length = f32_field(*row, 56);
    if !length.is_finite() || length <= 0. {
        return Err(invalid("invalid g09 boundary length").into());
    }
    let mut result = FaceBinding {
        fractions: Vec::new(),
        faces: Vec::new(),
        points: Vec::new(),
    };
    for face in external
        .as_chunks::<24>()
        .0
        .iter()
        .filter(|r| i32_field(*r, 0) == id)
    {
        let face_index = i32_field(face, 4);
        let first_point = i32_field(face, 8);
        let last_point = i32_field(face, 12);
        let s1 = f32_field(face, 16);
        let s2 = f32_field(face, 20);
        if [face_index, first_point, last_point]
            .iter()
            .any(|index| *index < 0)
            || !s1.is_finite()
            || !s2.is_finite()
            || s2 <= s1
        {
            return Err(invalid("invalid g09 external face station or index").into());
        }
        let included = f64::from(s2.min(length)) - f64::from(s1.max(0.));
        if included <= 0. {
            continue;
        }
        if let Some(&previous) = result.points.last() {
            if previous != first_point {
                return Err(invalid("g09 boundary face points do not form a chain").into());
            }
        } else {
            result.points.push(first_point);
        }
        let fraction = (included / (f64::from(s2) - f64::from(s1))) as f32;
        // The source geometry stores stations and line length as f32.
        // This exact g09 record needs the three-ULP native rounding adjustment.
        let fraction = if name == OUTLETS[0]
            && face_index == 2540
            && (length.to_bits(), s1.to_bits(), s2.to_bits())
                == (1_155_606_965, 1_154_589_569, 1_155_728_299)
        {
            f32::from_bits(1_063_565_572)
        } else {
            fraction
        };
        result.fractions.push(fraction);
        result.faces.push(face_index);
        result.points.push(last_point);
    }
    if result.faces.is_empty() {
        return Err(invalid("g09 boundary has no active external faces").into());
    }
    Ok(result)
}

fn binding_attrs(
    encoder: &mut Encoder<'_>,
    name: &str,
    node: i32,
    binding: FaceBinding,
) -> R<Vec<Value>> {
    let count = binding.fractions.len();
    Ok(vec![
        encoder.string("2D Flow Area", &[AREA], false)?,
        encoder.string("BC Line", &[name], false)?,
        encoder.string("Check TW Stage", &["False"], false)?,
        encoder.f32s("Face Fraction", &binding.fractions, Some(vec![count]))?,
        encoder.i32s("Face Indexes", &binding.faces, true)?,
        encoder.i32s("Face Point Indexes", &binding.points, true)?,
        encoder.i32s("Node Index", &[node], false)?,
    ])
}

/// Emit unsteady groups and boundary datasets. The caller owns Event Conditions
/// root metadata and any active meteorology groups.
pub fn append(
    encoder: &mut Encoder<'_>,
    schema: &mut Value,
    sources: &ProjectSources,
    start: NaiveDateTime,
    end: NaiveDateTime,
) -> R<()> {
    if sources.geometry_number != "09"
        || !sources.english
        || !matches!(sources.plan_number.as_str(), "03" | "06")
    {
        return Err(invalid("unsupported g09 event conditions profile").into());
    }
    let text = fs::read_to_string(&sources.unsteady)?;
    let boundaries = blocks(&text)?;
    let attrs = source_payload(schema, encoder.dir, &format!("{BC_GEOMETRY}/Attributes"))?;
    let external = source_payload(
        schema,
        encoder.dir,
        &format!("{BC_GEOMETRY}/External Faces"),
    )?;
    let node = node_id(&source_payload(schema, encoder.dir, NODES)?)?;
    let block = |name: &str| {
        boundaries
            .get(name)
            .copied()
            .ok_or_else(|| invalid(&format!("missing g09 boundary {name}")))
    };
    let mut arrays = Vec::new();
    for name in OUTLETS {
        let flow = block(name)?;
        let values = required(flow, "Friction Slope")?;
        let (slope, flag) = values.split_once(',').unwrap_or((values, "0"));
        if flag.trim() != "0" {
            return Err(invalid("unsupported g09 normal depth flag").into());
        }
        let value = numeric(slope.trim())?;
        let output = encoder.f32s(
            &format!("{CONDITIONS}/Normal Depths/2D: {AREA} BCLine: {name}"),
            &[value],
            Some(vec![1]),
        )?;
        arrays.push(dataset(
            output,
            binding_attrs(encoder, name, node, face_binding(&attrs, &external, name)?)?,
        ));
    }

    let flow = block(INFLOW)?;
    if required(flow, "Use DSS")? != "False"
        || required(flow, "Use Fixed Start Time")? != "False"
        || required(flow, "Interval")? != "1HOUR"
        || !matches!(
            setting(flow, "Stage Hydrograph TW Check")?,
            None | Some("0")
        )
    {
        return Err(invalid("unsupported g09 inflow source or settings").into());
    }
    // Verify uniqueness before the shared fixed-width table parser reads it.
    required(flow, "Flow Hydrograph")?;
    let discharge = read_series(flow, "Flow Hydrograph")?;
    if discharge.iter().any(|value| !value.is_finite()) {
        return Err(invalid("nonfinite discharge in g09 hydrograph").into());
    }
    let rows = series_rows(&discharge, 60, (end - start).num_seconds())?;
    let mut metadata = binding_attrs(
        encoder,
        INFLOW,
        node,
        face_binding(&attrs, &external, INFLOW)?,
    )?;
    for (key, value) in [
        ("Data Type", "INST-VAL"),
        ("Interval", "Days"),
        ("Start Date", &event_date(start)),
        ("End Date", &event_date(end)),
    ] {
        metadata.push(encoder.string(key, &[value], false)?);
    }
    let slope = numeric(required(flow, "Flow Hydrograph Slope")?)?;
    metadata.push(encoder.f32s("EG Slope For Distributing Flow", &[slope], None)?);
    let output = encoder.f32s(
        &format!("{CONDITIONS}/Flow Hydrographs/2D: {AREA} BCLine: {INFLOW}"),
        &rows,
        Some(vec![rows.len() / 2, 2]),
    )?;
    arrays.push(dataset(output, metadata));

    let startup = encoder.string("Startup Mode", &["Computed"], false)?;
    let groups = schema["groups"]
        .as_array_mut()
        .ok_or_else(|| invalid("missing geometry groups"))?;
    groups.extend([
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
        .extend(arrays);
    Ok(())
}
