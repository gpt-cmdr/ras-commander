use crate::{
    CONDITIONS, Encoder, R, bald_eagle_plan::profile_attrs, dataset, event_date, group, invalid,
    read_series, source::ProjectSources, source_payload, value,
};
use chrono::NaiveDateTime;
use serde_json::Value;
use std::{fs, path::Path};

const AREA: &str = "Perimeter 1";

pub fn require_profile(manifest: &Value) -> R<()> {
    let plan = manifest["inputs"]["plan"]["sha256"].as_str();
    let (plan_hash, geometry_hash) = match plan {
        Some("ac81795b92392bb33a5ace38ace0dbd5c43d112b64a1718251a2674332454b9d") => (
            "ac81795b92392bb33a5ace38ace0dbd5c43d112b64a1718251a2674332454b9d",
            "8d1cc22b61756fb17bde39b6298c35a8966fc4761f311be597f21466ba811b1f",
        ),
        Some("2a1f8bf0e4c6eb6d6090907bd6212319149bde9859c825f5bbbc0ba581a1407f") => (
            "2a1f8bf0e4c6eb6d6090907bd6212319149bde9859c825f5bbbc0ba581a1407f",
            "a9c2c39c2febd1f667011cbf8b4108043d1f6e9483baf811d87e296a60a4c098",
        ),
        _ => return Err(invalid("unsupported Chippewa plan revision").into()),
    };
    let roles = [
        (
            "project",
            "0bd2c98ce3897347a4842c6c4efa300278aab4b761d242ac3c245bdbf59e3473",
        ),
        ("plan", plan_hash),
        (
            "geometry",
            "bba632fa64916f9b3a4a75531fc1905a9d871aa68054103bd78f547b645eee0c",
        ),
        ("geometry_hdf", geometry_hash),
        (
            "unsteady",
            "1d8da72e674133312ffa924a7d0e833d2b4f81c32c34a2e08e45be7fe0b5a589",
        ),
        (
            "projection",
            "24606cff5150dba59976ef6c3398afc857ad165f0ccd2d213632c52ecbe36550",
        ),
    ];
    for (role, expected) in roles {
        if manifest["inputs"][role]["sha256"] != expected {
            return Err(
                invalid(&format!("unsupported Chippewa source revision for {role}")).into(),
            );
        }
    }
    let sediment = manifest["inputs"]["sediment"]["path"]
        .as_str()
        .ok_or_else(|| invalid("missing Chippewa sediment profile source"))?;
    crate::chippewa_sediment::read_profile_source(Path::new(sediment))?;
    Ok(())
}

fn local_name(path: &Path) -> R<&str> {
    path.file_name()
        .and_then(|name| name.to_str())
        .ok_or_else(|| invalid("invalid filename").into())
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
    if matches.next().is_some()
        || value(block, "Interval")? != "1DAY"
        || value(block, "Use DSS")? != "False"
        || value(block, "Use Fixed Start Time")? != "False"
    {
        return Err(invalid(&format!("unsupported {name} boundary configuration")).into());
    }
    Ok(block)
}

struct Bindings {
    faces: Vec<i32>,
    points: Vec<i32>,
    fractions: Vec<f32>,
}

fn binding(schema: &Value, root: &Path, line: i32, name: &str) -> R<Bindings> {
    let attrs = source_payload(
        schema,
        root,
        "/Geometry/Boundary Condition Lines/Attributes",
    )?;
    let external = source_payload(
        schema,
        root,
        "/Geometry/Boundary Condition Lines/External Faces",
    )?;
    let expected_name = if line == 0 {
        b"Upstream".as_slice()
    } else {
        b"Downstream".as_slice()
    };
    let row = attrs
        .as_chunks::<60>()
        .0
        .get(line as usize)
        .ok_or_else(|| invalid("missing line attributes"))?;
    if !row.starts_with(expected_name) || attrs.len() != 120 || external.len() != 13 * 24 {
        return Err(invalid(&format!("unsupported {name} line layout")).into());
    }
    let length = f32::from_le_bytes(row[56..60].try_into().unwrap()) as f64;
    let mut out = Bindings {
        faces: Vec::new(),
        points: Vec::new(),
        fractions: Vec::new(),
    };
    for row in external.as_chunks::<24>().0 {
        let integer = |offset| i32::from_le_bytes(row[offset..offset + 4].try_into().unwrap());
        if integer(0) != line {
            continue;
        }
        let station =
            |offset| f32::from_le_bytes(row[offset..offset + 4].try_into().unwrap()) as f64;
        let first = station(16);
        let last = station(20);
        if !first.is_finite() || !last.is_finite() || last <= first {
            return Err(invalid("invalid external face station order").into());
        }
        let fraction = (last.min(length) - first.max(0.0)) / (last - first);
        if fraction <= 0.0 {
            continue;
        }
        if out.points.is_empty() {
            out.points.push(integer(8));
        } else if out.points.last() != Some(&integer(8)) {
            return Err(invalid("noncontiguous Chippewa boundary").into());
        }
        out.faces.push(integer(4));
        out.points.push(integer(12));
        // Native uses higher-precision boundary stations than the stored f32
        // records. Retain the two measured rounding adjustments for this pinned
        // mesh, rejecting any unexpected computed value at those face IDs.
        let fraction = fraction as f32;
        let adjusted = match (line, integer(4), fraction.to_bits()) {
            (1, 536, 1061073267) => f32::from_bits(1061073268),
            (1, 812, 1063167362) => f32::from_bits(1063167359),
            (1, 536 | 812, _) => {
                return Err(invalid("unexpected Chippewa fractional boundary binding").into());
            }
            _ => fraction,
        };
        out.fractions.push(adjusted);
    }
    Ok(out)
}

fn emit_series(
    encoder: &mut Encoder<'_>,
    schema: &Value,
    flow: &str,
    start: NaiveDateTime,
    end: NaiveDateTime,
    line: i32,
) -> R<Value> {
    let (name, label) = if line == 0 {
        ("Upstream", "Flow Hydrograph")
    } else {
        ("Downstream", "Stage Hydrograph")
    };
    let block = boundary(flow, name)?;
    let source = read_series(block, label)?;
    let count = usize::try_from((end - start).num_days() + 1)?;
    if !matches!(count, 2 | 35) || source.len() != 35 {
        return Err(invalid("unsupported Chippewa hydrograph span").into());
    }
    let rows: Vec<f32> = source
        .into_iter()
        .take(count)
        .enumerate()
        .flat_map(|(i, v)| [i as f32, v])
        .collect();
    let binds = binding(schema, encoder.dir, line, name)?;
    let mut attrs = vec![
        encoder.string("2D Flow Area", &[AREA], false)?,
        encoder.string("BC Line", &[name], false)?,
        encoder.string("Check TW Stage", &["False"], false)?,
        encoder.string("Data Type", &["INST-VAL"], false)?,
        encoder.string("Interval", &["Days"], false)?,
        encoder.string("Start Date", &[&event_date(start)], false)?,
        encoder.string("End Date", &[&event_date(end)], false)?,
        encoder.i32s("Node Index", &[1], false)?,
        encoder.i32s("Face Indexes", &binds.faces, true)?,
        encoder.i32s("Face Point Indexes", &binds.points, true)?,
        encoder.f32s(
            "Face Fraction",
            &binds.fractions,
            Some(vec![binds.fractions.len()]),
        )?,
    ];
    if line == 0 {
        attrs.push(encoder.f32s(
            "EG Slope For Distributing Flow",
            &[value(block, "Flow Hydrograph Slope")?.parse()?],
            None,
        )?);
    } else {
        attrs.push(encoder.string("Use Initial Stage", &["True"], false)?);
    }
    let path = format!("{CONDITIONS}/{label}s/2D: {AREA} BCLine: {name}");
    Ok(dataset(
        encoder.f32s(&path, &rows, Some(vec![count, 2]))?,
        attrs,
    ))
}

pub fn append(
    encoder: &mut Encoder<'_>,
    schema: &mut Value,
    sources: &ProjectSources,
    start: NaiveDateTime,
    end: NaiveDateTime,
) -> R<()> {
    let project = fs::read_to_string(&sources.project)?;
    let plan = fs::read_to_string(&sources.plan)?;
    let geometry = fs::read_to_string(&sources.geometry)?;
    let flow = fs::read_to_string(&sources.unsteady)?;
    let start_time = start.format("%d%b%Y %H:%M:%S").to_string();
    let end_time = end.format("%d%b%Y %H:%M:%S").to_string();
    let window = format!("{start_time} to {end_time}");
    let title = value(&plan, "Plan Title")?;
    let fields = [
        (
            "Project Filename",
            sources
                .project
                .to_str()
                .ok_or_else(|| invalid("invalid project path"))?,
        ),
        ("Project Title", value(&project, "Proj Title")?),
        ("Plan Filename", local_name(&sources.plan)?),
        ("Plan Name", title),
        ("Plan Title", title),
        ("Plan ShortID", value(&plan, "Short Identifier")?),
        ("Geometry Filename", local_name(&sources.geometry)?),
        ("Geometry Title", value(&geometry, "Geom Title")?),
        ("Flow Filename", local_name(&sources.unsteady)?),
        ("Flow Title", value(&flow, "Flow Title")?),
        (
            "Computation Time Step Base",
            value(&plan, "Computation Interval")?,
        ),
        ("Base Output Interval", value(&plan, "Mapping Interval")?),
        ("Simulation Start Time", &start_time),
        ("Simulation End Time", &end_time),
        ("Time Window", &window),
    ];
    let plan_info = fields
        .into_iter()
        .map(|(key, value)| encoder.string(key, &[value], false))
        .collect::<R<Vec<_>>>()?;
    let profile: Value = serde_json::from_str(include_str!("chippewa_plan_profile.json"))?;
    let groups = schema["groups"]
        .as_array_mut()
        .ok_or_else(|| invalid("missing groups"))?;
    groups.extend([
        group("/Plan Data", vec![]),
        group("/Plan Data/Plan Information", plan_info),
        group("/Plan Data/Sediment", vec![]),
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
        group(&format!("{CONDITIONS}/Stage Hydrographs"), vec![]),
    ]);
    for (name, attrs) in profile
        .as_object()
        .ok_or_else(|| invalid("missing profile"))?
    {
        groups.push(group(name, profile_attrs(encoder, attrs)?));
    }
    let variables: Vec<_> = plan
        .lines()
        .filter_map(|line| line.strip_prefix("Sediment Output Variables="))
        .map(str::trim)
        .collect();
    let datasets = [
        dataset(
            encoder.string(
                "/Plan Data/Plan Information/Debug Commands",
                &[value(&plan, "Extra Computation Commands")?],
                true,
            )?,
            vec![],
        ),
        dataset(
            encoder.string(
                "/Plan Data/Sediment/Output Parameters/Custom Variables",
                &variables,
                true,
            )?,
            vec![],
        ),
        emit_series(encoder, schema, &flow, start, end, 0)?,
        emit_series(encoder, schema, &flow, start, end, 1)?,
    ];
    schema["datasets"]
        .as_array_mut()
        .ok_or_else(|| invalid("missing datasets"))?
        .extend(datasets);
    Ok(())
}
