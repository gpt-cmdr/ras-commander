//! Source-built plan HDF for the pinned Davis p02 qualification profile.
//!
//! Compiled geometry contains the two areas, pipes and pump. This module
//! assembles the plan and event groups without reading a native plan HDF.

use crate::{
    CONDITIONS, Encoder, R, bald_eagle_plan::profile_attrs, dataset, event_date, group, invalid,
    invoke_writer, parse_dates, read_series, source::ProjectSources, source_payload, value,
};
use serde_json::Value;
use std::{fs, path::Path};

const MODEL: &str = "DavisStormSystem";
const NORMAL_AREA: &str = "DS Channel";
const NORMAL_LINE: &str = "DS Normal";
const PRECIP_AREA: &str = "area2";
const NORMAL_GROUP: &str = "/Event Conditions/Unsteady/Boundary Conditions/Normal Depths";
const PRECIP_GROUP: &str =
    "/Event Conditions/Unsteady/Boundary Conditions/Precipitation Hydrographs";

pub(crate) fn require_profile(sources: &ProjectSources, manifest: &Value) -> R<()> {
    if !sources.english
        || sources.sediment_active
        || sources.plan_number != "02"
        || sources.geometry_number != "02"
        || sources.project.file_stem().and_then(|name| name.to_str()) != Some(MODEL)
    {
        return Err(invalid("expected the English-unit Davis p02/g02 profile").into());
    }
    let expected = [
        (
            "project",
            "225c1bd2da2518167a28a50a4bc3b662f012e80a93be41d160f09a148241cfe8",
        ),
        (
            "plan",
            "4c40e241858e50be823fe15981fab4a89ab54ff9899c34b89c3f780b97e208cb",
        ),
        (
            "geometry",
            "a52ab0bb946bd4f298bc3de9b7bcce39f2da3f92d524e3adfdc5c78d482182bb",
        ),
        (
            "geometry_hdf",
            "2ed81225f36f3e2284829e42cbf81a1f86a8067487cea1e51f5971cbfee8f9c3",
        ),
        (
            "unsteady",
            "ca8b52397ce0967d7d783dd48d5f921dce1fbb407bbfa12619301d955e9ed821",
        ),
        (
            "projection",
            "2d90abe8d55311bc4bd576fdcf4c9d36597adaa05f36d40a1691e5e353414ae2",
        ),
    ];
    for (role, hash) in expected {
        if manifest["inputs"][role]["sha256"] != hash {
            return Err(invalid(&format!("unsupported Davis source revision for {role}")).into());
        }
    }
    Ok(())
}

fn boundary<'a>(flow: &'a str, area: &str, line: &str) -> R<&'a str> {
    let mut matches = flow.split("\nBoundary Location=").skip(1).filter(|block| {
        block.lines().next().is_some_and(|location| {
            let fields: Vec<_> = location.split(',').map(str::trim).collect();
            fields.get(5) == Some(&area) && fields.get(7) == Some(&line)
        })
    });
    let block = matches
        .next()
        .ok_or_else(|| invalid("missing Davis boundary"))?;
    if matches.next().is_some() {
        return Err(invalid("duplicate Davis boundary").into());
    }
    Ok(block)
}

fn decode_i32(bytes: &[u8]) -> i32 {
    i32::from_le_bytes(bytes.try_into().expect("four-byte field"))
}

fn area_node(schema: &Value, dir: &Path, area: &str) -> R<i32> {
    let records = source_payload(
        schema,
        dir,
        "/Geometry/GeomPreprocess/Node Info/Node Attributes",
    )?;
    let (rows, remainder) = records.as_chunks::<76>();
    if !remainder.is_empty() {
        return Err(invalid("invalid Davis node record width").into());
    }
    let leading_value = |field: &[u8], expected: &str| {
        field.starts_with(expected.as_bytes())
            && field[expected.len()..]
                .iter()
                .all(|byte| *byte == 0 || *byte == b' ')
    };
    let mut matches = rows.iter().enumerate().filter(|(_, row)| {
        leading_value(&row[40..56], area) && leading_value(&row[56..72], "2D Area")
    });
    match (matches.next(), matches.next()) {
        (Some((index, _)), None) => Ok(i32::try_from(index + 1)?),
        _ => Err(invalid("Davis boundary must identify one compiled 2D node").into()),
    }
}

fn normal_attrs(encoder: &mut Encoder<'_>, schema: &Value) -> R<Vec<Value>> {
    let root = "/Geometry/Boundary Condition Lines";
    let attrs = source_payload(schema, encoder.dir, &format!("{root}/Attributes"))?;
    let face = source_payload(schema, encoder.dir, &format!("{root}/External Faces"))?;
    if attrs.len() != 60
        || !attrs.starts_with(NORMAL_LINE.as_bytes())
        || !attrs[32..].starts_with(NORMAL_AREA.as_bytes())
        || !attrs[48..].starts_with(b"External")
        || face.len() != 24
        || decode_i32(&face[..4]) != 0
    {
        return Err(invalid("unsupported Davis external-boundary layout").into());
    }
    let length = f32::from_bits(decode_i32(&attrs[56..60]) as u32);
    let start = f32::from_bits(decode_i32(&face[16..20]) as u32);
    let extent = f32::from_bits(decode_i32(&face[20..24]) as u32);
    let fraction = ((f64::from(length) - f64::from(start)) / f64::from(extent)) as f32;
    if fraction.to_bits() != 1_063_174_958 {
        return Err(invalid("unexpected Davis external-boundary fraction").into());
    }
    // This profile's native fraction is one ULP below the fraction calculated
    // from the stored f32 stations for its single partially intersecting face.
    let fraction = f32::from_bits(1_063_174_957);
    let node = area_node(schema, encoder.dir, NORMAL_AREA)?;
    Ok(vec![
        encoder.string("2D Flow Area", &[NORMAL_AREA], false)?,
        encoder.string("BC Line", &[NORMAL_LINE], false)?,
        encoder.string("Check TW Stage", &["False"], false)?,
        encoder.f32s("Face Fraction", &[fraction], Some(vec![1]))?,
        encoder.i32s("Face Indexes", &[decode_i32(&face[4..8])], true)?,
        encoder.i32s(
            "Face Point Indexes",
            &[decode_i32(&face[8..12]), decode_i32(&face[12..16])],
            true,
        )?,
        encoder.i32s("Node Index", &[node], false)?,
    ])
}

fn name(path: &Path) -> R<&str> {
    path.file_name()
        .and_then(|name| name.to_str())
        .ok_or_else(|| invalid("invalid Davis file name").into())
}

pub(crate) fn append(
    encoder: &mut Encoder<'_>,
    schema: &mut Value,
    sources: &ProjectSources,
) -> R<()> {
    let plan = fs::read_to_string(&sources.plan)?;
    let project = fs::read_to_string(&sources.project)?;
    let geometry = fs::read_to_string(&sources.geometry)?;
    let flow = fs::read_to_string(&sources.unsteady)?;
    let (start, end) = parse_dates(&plan)?;
    let start_text = start.format("%d%b%Y %H:%M:%S").to_string();
    let end_text = end.format("%d%b%Y %H:%M:%S").to_string();
    let window = format!("{start_text} to {end_text}");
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
        ("Plan Filename", name(&sources.plan)?),
        ("Plan Name", title),
        ("Plan Title", title),
        ("Plan ShortID", value(&plan, "Short Identifier")?),
        ("Geometry Filename", name(&sources.geometry)?),
        ("Geometry Title", value(&geometry, "Geom Title")?),
        ("Flow Filename", name(&sources.unsteady)?),
        ("Flow Title", value(&flow, "Flow Title")?),
        (
            "Computation Time Step Base",
            value(&plan, "Computation Interval")?,
        ),
        ("Base Output Interval", value(&plan, "Mapping Interval")?),
        ("Simulation Start Time", start_text.as_str()),
        ("Simulation End Time", end_text.as_str()),
        ("Time Window", window.as_str()),
    ];
    let info = fields
        .into_iter()
        .map(|(key, item)| encoder.string(key, &[item], false))
        .collect::<R<Vec<_>>>()?;
    let profile: Value = serde_json::from_str(include_str!("davis_p02_profile.json"))?;
    let parameters = profile_attrs(encoder, &profile)?;
    let groups = schema["groups"]
        .as_array_mut()
        .ok_or_else(|| invalid("missing groups"))?;
    groups.extend([
        group("/Plan Data", vec![]),
        group("/Plan Data/Plan Information", info),
        group("/Plan Data/Plan Parameters", parameters),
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
        group(NORMAL_GROUP, vec![]),
        group(PRECIP_GROUP, vec![]),
    ]);

    let normal = boundary(&flow, NORMAL_AREA, NORMAL_LINE)?;
    let slope: f32 = value(normal, "Friction Slope")?
        .split_once(',')
        .ok_or_else(|| invalid("invalid Davis normal depth"))?
        .0
        .parse()?;
    let normal_attributes = normal_attrs(encoder, schema)?;
    let path = format!("{NORMAL_GROUP}/2D: {NORMAL_AREA} BCLine: {NORMAL_LINE}");
    let normal_depth = dataset(
        encoder.f32s(&path, &[slope], Some(vec![1]))?,
        normal_attributes,
    );

    // Keep the area-boundary hydrograph even though the global meteorology
    // switch is off. Native retains the authored 21 values in this block.
    let precipitation = boundary(&flow, PRECIP_AREA, "")?;
    if value(&flow, "Precipitation Mode")? != "Disable"
        || value(precipitation, "Interval")? != "1HOUR"
        || value(precipitation, "Use DSS")? != "False"
    {
        return Err(invalid("unsupported Davis precipitation boundary").into());
    }
    let source = read_series(precipitation, "Precipitation Hydrograph")?;
    let rows: Vec<_> = source
        .iter()
        .enumerate()
        .flat_map(|(i, value)| [i as f32 / 24.0, *value])
        .collect();
    let precip_node = area_node(schema, encoder.dir, PRECIP_AREA)?;
    let precip_attributes = vec![
        encoder.string("2D Flow Area", &[PRECIP_AREA], false)?,
        encoder.string("Data Type", &["PER-CUM"], false)?,
        encoder.string("Interval", &["Days"], false)?,
        encoder.string("Start Date", &[&event_date(start)], false)?,
        encoder.string("End Date", &[&event_date(end)], false)?,
        encoder.i32s("Node Index", &[precip_node], false)?,
    ];
    let path = format!("{PRECIP_GROUP}/2D: {PRECIP_AREA}");
    let rain = dataset(
        encoder.f32s(&path, &rows, Some(vec![source.len(), 2]))?,
        precip_attributes,
    );

    let debug_commands: Vec<_> = plan
        .lines()
        .filter_map(|line| line.strip_prefix("Extra Computation Commands="))
        .map(str::trim)
        .collect();
    if debug_commands != ["", ""] {
        return Err(invalid("unexpected Davis debug commands").into());
    }
    let debug = dataset(
        encoder.data(
            "/Plan Data/Plan Information/Debug Commands",
            Some(vec![debug_commands.len()]),
            "03001300000001000000",
            1,
            &[0; 2],
        )?,
        vec![],
    );
    schema["datasets"]
        .as_array_mut()
        .ok_or_else(|| invalid("missing datasets"))?
        .extend([normal_depth, rain, debug]);
    Ok(())
}

/// Emit one new HDF file. Use the native sidecars only as a solver control.
pub fn build(sources: &ProjectSources, writer: &Path, destination: &Path) -> R<()> {
    let original = sources.manifest()?;
    require_profile(sources, &original)?;
    let parent = destination
        .parent()
        .filter(|path| !path.as_os_str().is_empty())
        .unwrap_or_else(|| Path::new("."));
    if destination.exists() {
        return Err(invalid("Davis output already exists").into());
    }
    let work = tempfile::Builder::new()
        .prefix(".davis-hdf-")
        .tempdir_in(parent)?;
    let schema_dir = work.path().join("schema");
    invoke_writer(
        writer,
        &[Path::new("export"), &sources.geometry_hdf, &schema_dir],
    )?;
    let manifest = schema_dir.join("schema.json");
    let mut schema: Value = serde_json::from_slice(&fs::read(&manifest)?)?;
    append(
        &mut Encoder {
            dir: &schema_dir,
            next: 0,
        },
        &mut schema,
        sources,
    )?;
    fs::write(&manifest, serde_json::to_vec_pretty(&schema)?)?;
    let built = work.path().join("davis.tmp.hdf");
    invoke_writer(writer, &[&manifest, &built])?;
    if sources.manifest()? != original {
        return Err(invalid("Davis input changed during assembly").into());
    }
    let mut staged = tempfile::NamedTempFile::new_in(parent)?;
    std::io::copy(&mut fs::File::open(built)?, &mut staged)?;
    staged.as_file().sync_all()?;
    staged.persist_noclobber(destination)?;
    Ok(())
}
