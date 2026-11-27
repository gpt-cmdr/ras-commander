//! Compiled Klawitter p01 plan HDF for the pinned HEC-RAS 7.0.1 geometry.
//!
//! Geometry comes from the compiled .g01.hdf, the initial pond extent is
//! derived from its wettable face connectivity, and the boundary series come
//! from the authored DSS7 pathnames. Only the typed plan defaults come from
//! the reference handoff.

use crate::{
    CONDITIONS, Encoder, R, bald_eagle_plan::profile_attrs, dataset, event_date, group, invalid,
    invoke_writer, parse_dates, source::assessment, source_payload, value,
};
use chrono::{NaiveDate, NaiveDateTime};
use dss_core::dss7::{Dss7File, TsReadOptions, TsWindow};
use serde_json::{Value, json};
use std::{
    fs,
    path::{Path, PathBuf},
};

const MODEL: &str = "KLW_2D";
const AREA: &str = "Perimeter 1";
const FLOW: &str = "/Event Conditions/Unsteady/Boundary Conditions/Flow Hydrographs";
const INITIAL: &str = "/Event Conditions/Unsteady/Initial Conditions";
const U8: &str = "0300100000000100000000000800";
const STRING32: &str = "03001300000020000000";

struct Inputs {
    project: PathBuf,
    plan: PathBuf,
    geometry: PathBuf,
    geometry_hdf: PathBuf,
    unsteady: PathBuf,
    mapper: PathBuf,
    projection: PathBuf,
    dss: PathBuf,
}

fn exact_file(directory: &Path, name: &str) -> R<PathBuf> {
    let mut exact = None;
    for entry in fs::read_dir(directory)? {
        let entry = entry?;
        let filename = entry.file_name();
        if let Some(actual) = filename.to_str()
            && actual.eq_ignore_ascii_case(name)
        {
            if actual != name || exact.is_some() || !entry.file_type()?.is_file() {
                return Err(invalid(&format!("invalid Klawitter source {name}")).into());
            }
            exact = Some(entry.path());
        }
    }
    exact.ok_or_else(|| invalid(&format!("missing Klawitter source {name}")).into())
}

impl Inputs {
    fn resolve(project: &Path, plan: &str) -> R<Self> {
        if !matches!(plan, "01" | "p01")
            || project.file_name().and_then(|p| p.to_str()) != Some("KLW_2D.prj")
        {
            return Err(invalid("expected the English-unit Klawitter p01 project").into());
        }
        let model_dir = project
            .parent()
            .filter(|p| !p.as_os_str().is_empty())
            .unwrap_or(Path::new("."));
        let tutorial_dir = fs::canonicalize(model_dir)?;
        let tutorial_dir = tutorial_dir
            .parent()
            .ok_or_else(|| invalid("missing Klawitter tutorial directory"))?;
        Ok(Self {
            project: exact_file(model_dir, "KLW_2D.prj")?,
            plan: exact_file(model_dir, "KLW_2D.p01")?,
            geometry: exact_file(model_dir, "KLW_2D.g01")?,
            geometry_hdf: exact_file(model_dir, "KLW_2D.g01.hdf")?,
            unsteady: exact_file(model_dir, "KLW_2D.u01")?,
            mapper: exact_file(model_dir, "KLW_2D.rasmap")?,
            // The authored Mapper and flow refer to these tutorial siblings.
            projection: exact_file(&tutorial_dir.join("Imports"), "Nodes.prj")?,
            dss: exact_file(&tutorial_dir.join("Data"), "KLW_HYD.dss")?,
        })
    }

    fn manifest(&self) -> R<Value> {
        Ok(json!({
            "project": assessment(&self.project)?,
            "plan": assessment(&self.plan)?,
            "geometry": assessment(&self.geometry)?,
            "geometry_hdf": assessment(&self.geometry_hdf)?,
            "unsteady": assessment(&self.unsteady)?,
            "mapper": assessment(&self.mapper)?,
            "projection": assessment(&self.projection)?,
            "boundary_dss": assessment(&self.dss)?,
        }))
    }
}

fn require_profile(manifest: &Value) -> R<()> {
    let expected = [
        (
            "project",
            "b22075122bafe80a853364f79dcfb5cc9cef97fdcbfde4436b06ea301dec9762",
        ),
        (
            "geometry",
            "8f83a1a9ad2de8454c4a10649e07ec71052a61c94c5d933d2ee212b178f36365",
        ),
        (
            "geometry_hdf",
            "3f120e22d83804335da9a8167ee05d279c7f44e5101193496244e7c71292b557",
        ),
        (
            "unsteady",
            "f0eb02bfe9de842c4f0582c2253ce343a1f1d52e64aad3eb01521becc421ef13",
        ),
        (
            "mapper",
            "10faf0163db7c2237522d07fb2a49a76bb33c001e985a72c7d03d042dee70ff7",
        ),
        (
            "projection",
            "0f892ce0afc568f25abc55b8d7ee144869d33acafba6c1b09cb6508a961c75a0",
        ),
    ];
    for (role, hash) in expected {
        if manifest[role]["sha256"] != hash {
            return Err(
                invalid(&format!("unsupported Klawitter source revision for {role}")).into(),
            );
        }
    }
    // The capture toggles the detailed diagnostic log. Accept the authored
    // and captured plan revisions, which otherwise have the same bytes.
    if !matches!(
        manifest["plan"]["sha256"].as_str(),
        Some(
            "8f4946ce2cf423721bb3d9fe88a60d204ef3014c92d3680d6928235820ad1f23"
                | "5b98507021a1599eca4bd88ff85d8be944fd8bfc99950b5ce0c5252423f4a421"
        )
    ) {
        return Err(invalid("unsupported Klawitter plan revision").into());
    }
    Ok(())
}

fn ascii_field(bytes: &[u8]) -> R<&str> {
    Ok(std::str::from_utf8(bytes)?.trim_end_matches(['\0', ' ']))
}

fn area_node(schema: &Value, dir: &Path) -> R<i32> {
    let raw = source_payload(
        schema,
        dir,
        "/Geometry/GeomPreprocess/Node Info/Node Attributes",
    )?;
    let (nodes, remainder) = raw.as_chunks::<76>();
    if !remainder.is_empty() {
        return Err(invalid("invalid Klawitter geometry node width").into());
    }
    let mut matching = Vec::new();
    for (index, node) in nodes.iter().enumerate() {
        if ascii_field(&node[40..56])? == AREA && ascii_field(&node[56..72])? == "2D Area" {
            matching.push(i32::try_from(index + 1)?);
        }
    }
    match matching.as_slice() {
        [node] => Ok(*node),
        _ => Err(invalid("Klawitter requires exactly one matching 2D area node").into()),
    }
}

fn wet_cells(schema: &Value, dir: &Path, name: &str, stage: f32) -> R<Vec<f32>> {
    let point = source_payload(schema, dir, "/Geometry/IC Points/Attributes")?;
    if point.len() != 52
        || ascii_field(&point[..32])? != name
        || ascii_field(&point[32..48])? != AREA
    {
        return Err(invalid("Klawitter initial point does not match compiled geometry").into());
    }
    let seed = usize::try_from(i32::from_le_bytes(point[48..52].try_into()?))?;
    let root = format!("/Geometry/2D Flow Areas/{AREA}");
    let cells = source_payload(schema, dir, &format!("{root}/Cells Minimum Elevation"))?;
    let faces = source_payload(schema, dir, &format!("{root}/Faces Cell Indexes"))?;
    let minimums = source_payload(schema, dir, &format!("{root}/Faces Minimum Elevation"))?;
    let (cell_rows, c_tail) = cells.as_chunks::<4>();
    let (face_rows, f_tail) = faces.as_chunks::<8>();
    let (minimum_rows, m_tail) = minimums.as_chunks::<4>();
    if !c_tail.is_empty()
        || !f_tail.is_empty()
        || !m_tail.is_empty()
        || seed >= cell_rows.len()
        || face_rows.len() != minimum_rows.len()
    {
        return Err(invalid("invalid Klawitter wet-cell geometry dimensions").into());
    }
    let mut neighbors = vec![Vec::new(); cell_rows.len()];
    for (face, minimum) in face_rows.iter().zip(minimum_rows) {
        let a = usize::try_from(i32::from_le_bytes(face[..4].try_into()?))?;
        let b = usize::try_from(i32::from_le_bytes(face[4..].try_into()?))?;
        if a >= neighbors.len() || b >= neighbors.len() {
            return Err(invalid("Klawitter wet-cell face index is out of range").into());
        }
        if f32::from_le_bytes(*minimum) <= stage {
            neighbors[a].push(b);
            neighbors[b].push(a);
        }
    }
    // Native dry initial conditions carry the negative quiet NaN bit pattern.
    let mut water = vec![f32::from_bits(0xffc0_0000); cell_rows.len()];
    water[seed] = stage;
    let mut queue = vec![seed];
    while let Some(cell) = queue.pop() {
        for &neighbor in &neighbors[cell] {
            if water[neighbor].is_nan() {
                water[neighbor] = stage;
                queue.push(neighbor);
            }
        }
    }
    Ok(water)
}

fn initial_datasets(encoder: &mut Encoder<'_>, schema: &Value, flow: &str) -> R<Vec<Value>> {
    let fields: Vec<_> = value(flow, "IC Point Elev")?
        .split(',')
        .map(str::trim)
        .collect();
    let [name, elevation, fixed] = fields.as_slice() else {
        return Err(invalid("invalid Klawitter initial point").into());
    };
    let elevation: f32 = elevation.parse()?;
    let fixed: u8 = fixed.parse()?;
    if !elevation.is_finite() || fixed > 1 || name.len() > 32 {
        return Err(invalid("invalid Klawitter initial point fields").into());
    }
    let water = wet_cells(schema, encoder.dir, name, elevation)?;
    let mut padded = [b' '; 32];
    padded[..name.len()].copy_from_slice(name.as_bytes());
    Ok(vec![
        dataset(
            encoder.f32s(
                &format!("{INITIAL}/2D Flow Areas/{AREA}"),
                &water,
                Some(vec![water.len()]),
            )?,
            vec![],
        ),
        dataset(
            encoder.f32s(
                &format!("{INITIAL}/IC Point Elevations"),
                &[elevation],
                Some(vec![1]),
            )?,
            vec![],
        ),
        dataset(
            encoder.data(
                &format!("{INITIAL}/IC Point Fixed"),
                Some(vec![1]),
                U8,
                1,
                &[fixed],
            )?,
            vec![],
        ),
        dataset(
            encoder.data(
                &format!("{INITIAL}/IC Point Names"),
                Some(vec![1]),
                STRING32,
                32,
                &padded,
            )?,
            vec![],
        ),
    ])
}

fn boundary_datasets(
    encoder: &mut Encoder<'_>,
    schema: &Value,
    flow: &str,
    dss: &Path,
    start: NaiveDateTime,
    end: NaiveDateTime,
) -> R<Vec<Value>> {
    let epoch = NaiveDate::from_ymd_opt(1899, 12, 31)
        .expect("HEC epoch date")
        .and_hms_opt(0, 0, 0)
        .expect("HEC epoch time");
    let start_s = (start - epoch).num_seconds();
    let end_s = (end - epoch).num_seconds();
    let interval = 900;
    let duration = end_s - start_s;
    if duration < 0 || duration % interval != 0 {
        return Err(invalid("Klawitter plan window is not aligned to DSS interval").into());
    }
    let count = usize::try_from(duration / interval + 1)?;
    let node = area_node(schema, encoder.dir)?;
    let raw = source_payload(
        schema,
        encoder.dir,
        "/Geometry/Boundary Condition Lines/Attributes",
    )?;
    let (compiled, remainder) = raw.as_chunks::<60>();
    let mut reader = Dss7File::open(dss)?;
    let catalog = reader.catalog()?;
    let options = TsReadOptions {
        window: Some(TsWindow {
            start: start_s,
            end: end_s,
        }),
        trim_missing: false,
    };
    let mut outputs = Vec::new();
    let mut names = std::collections::BTreeSet::new();
    for block in flow.split("\nBoundary Location=").skip(1) {
        let location: Vec<_> = block
            .lines()
            .next()
            .unwrap_or("")
            .split(',')
            .map(str::trim)
            .collect();
        let Some((&AREA, &line)) = location.get(5).zip(location.get(7)) else {
            return Err(invalid("Klawitter boundary does not target the supported 2D area").into());
        };
        if line.is_empty()
            || !names.insert(line)
            || value(block, "Use DSS")? != "True"
            || value(block, "Use Fixed Start Time")? != "False"
            || value(block, "Stage Hydrograph TW Check")? != "0"
            || value(block, "DSS File")? != r"..\Data\KLW_HYD.dss"
        {
            return Err(invalid("unsupported Klawitter flow boundary configuration").into());
        }
        let mut matches = 0;
        for record in compiled {
            if ascii_field(&record[..32])? == line
                && ascii_field(&record[32..48])? == AREA
                && ascii_field(&record[48..56])? == "Internal"
            {
                matches += 1;
            }
        }
        if matches != 1 {
            return Err(
                invalid("Klawitter boundary does not match one internal geometry line").into(),
            );
        }
        let pathname = value(block, "DSS Path")?;
        let decoded = reader.read_ts_with_catalog(&catalog, pathname.as_bytes(), &options)?;
        let values = decoded.ts.values.to_f64();
        if decoded.ts.units != "CFS"
            || decoded.ts.data_type != "INST-VAL"
            || decoded.ts.time_zone.is_some()
            || decoded.ts.quality.is_some()
            || decoded.meta.pattern
            || values.len() != count
            || decoded.ts.times.len() != count
            || !matches!(decoded.ts.record_type, 100 | 105)
        {
            return Err(invalid(&format!("unexpected Klawitter DSS7 record {pathname}")).into());
        }
        let mut rows = Vec::with_capacity(count * 2);
        for (index, (&time, flow)) in decoded.ts.times.iter().zip(values).enumerate() {
            if time != start_s + i64::try_from(index)? * interval
                || !flow.is_finite()
                || flow < 0.0
                || flow > f64::from(f32::MAX)
            {
                return Err(invalid(&format!(
                    "invalid time or flow in Klawitter DSS7 record {pathname}"
                ))
                .into());
            }
            rows.extend([((time - start_s) as f64 / 86_400.0) as f32, flow as f32]);
        }
        let path = format!("{FLOW}/2D: {AREA} BCLine: {line}");
        let attrs = vec![
            encoder.string("2D Flow Area", &[AREA], false)?,
            encoder.string("BC Line", &[line], false)?,
            encoder.string("Check TW Stage", &["False"], false)?,
            encoder.string("Data Type", &[&decoded.ts.data_type], false)?,
            encoder.string("Interval", &["Days"], false)?,
            encoder.string("Start Date", &[&event_date(start)], false)?,
            encoder.string("End Date", &[&event_date(end)], false)?,
            encoder.i32s("Node Index", &[node], false)?,
        ];
        outputs.push(dataset(
            encoder.f32s(&path, &rows, Some(vec![count, 2]))?,
            attrs,
        ));
    }
    if outputs.len() != compiled.len() || outputs.len() != 5 || !remainder.is_empty() {
        return Err(invalid("Klawitter requires five compiled DSS7 boundaries").into());
    }
    Ok(outputs)
}

fn append(encoder: &mut Encoder<'_>, schema: &mut Value, inputs: &Inputs) -> R<()> {
    // Older projects can carry Windows-1252 labels in optional plot records.
    // Decode the authored title field without interpreting those bytes.
    let project = fs::read(&inputs.project)?;
    let project_title = project
        .split(|byte| *byte == b'\n')
        .find_map(|line| line.strip_prefix(b"Proj Title="))
        .ok_or_else(|| invalid("missing Klawitter project title"))?;
    let project_title = std::str::from_utf8(project_title)?.trim();
    let plan = fs::read_to_string(&inputs.plan)?;
    let geometry = fs::read_to_string(&inputs.geometry)?;
    let flow = fs::read_to_string(&inputs.unsteady)?;
    let (start, end) = parse_dates(&plan)?;
    let start_text = start.format("%d%b%Y %H:%M:%S").to_string();
    let end_text = end.format("%d%b%Y %H:%M:%S").to_string();
    let window = format!("{start_text} to {end_text}");
    let title = value(&plan, "Plan Title")?;
    let project_filename = inputs
        .project
        .to_str()
        .ok_or_else(|| invalid("invalid Klawitter project path"))?;
    let fields = [
        ("Project Filename", project_filename),
        ("Project Title", project_title),
        ("Plan Filename", "KLW_2D.p01"),
        ("Plan Name", title),
        ("Plan Title", title),
        ("Plan ShortID", value(&plan, "Short Identifier")?),
        ("Geometry Filename", "KLW_2D.g01"),
        ("Geometry Title", value(&geometry, "Geom Title")?),
        ("Flow Filename", "KLW_2D.u01"),
        ("Flow Title", value(&flow, "Flow Title")?),
        (
            "Computation Time Step Base",
            value(&plan, "Computation Interval")?,
        ),
        ("Base Output Interval", value(&plan, "Mapping Interval")?),
        ("Simulation Start Time", &start_text),
        ("Simulation End Time", &end_text),
        ("Time Window", &window),
    ];
    let info = fields
        .into_iter()
        .map(|(key, item)| encoder.string(key, &[item], false))
        .collect::<R<Vec<_>>>()?;
    let profile: Value = serde_json::from_str(include_str!("klawitter_p01_profile.json"))?;
    let parameters = profile_attrs(encoder, &profile)?;
    schema["groups"]
        .as_array_mut()
        .ok_or_else(|| invalid("missing groups"))?
        .extend([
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
            group(CONDITIONS, vec![]),
            group(FLOW, vec![]),
            group(
                INITIAL,
                vec![encoder.string("Startup Mode", &["Computed"], false)?],
            ),
            group(&format!("{INITIAL}/2D Flow Areas"), vec![]),
        ]);
    let mut events = boundary_datasets(encoder, schema, &flow, &inputs.dss, start, end)?;
    events.extend(initial_datasets(encoder, schema, &flow)?);
    schema["datasets"]
        .as_array_mut()
        .ok_or_else(|| invalid("missing datasets"))?
        .extend(events);
    Ok(())
}

/// Publish a fresh HDF and return the assessments of the exact inputs read.
pub(crate) fn compile(project: &Path, plan: &str, writer: &Path, output: &Path) -> R<Value> {
    let inputs = Inputs::resolve(project, plan)?;
    let manifest = inputs.manifest()?;
    require_profile(&manifest)?;
    let parent = output
        .parent()
        .filter(|p| !p.as_os_str().is_empty())
        .unwrap_or(Path::new("."));
    if output.exists() {
        return Err(invalid("Klawitter output already exists").into());
    }
    let work = tempfile::Builder::new()
        .prefix(".klawitter-hdf-")
        .tempdir_in(parent)?;
    let directory = work.path().join("schema");
    invoke_writer(
        writer,
        &[Path::new("export"), &inputs.geometry_hdf, &directory],
    )?;
    let schema_path = directory.join("schema.json");
    let mut schema: Value = serde_json::from_slice(&fs::read(&schema_path)?)?;
    append(
        &mut Encoder {
            dir: &directory,
            next: 0,
        },
        &mut schema,
        &inputs,
    )?;
    fs::write(&schema_path, serde_json::to_vec_pretty(&schema)?)?;
    let built = work.path().join(format!("{MODEL}.p01.tmp.hdf"));
    invoke_writer(writer, &[&schema_path, &built])?;
    if inputs.manifest()? != manifest {
        return Err(invalid("Klawitter input changed during assembly").into());
    }
    let mut staged = tempfile::NamedTempFile::new_in(parent)?;
    std::io::copy(&mut fs::File::open(built)?, &mut staged)?;
    staged.as_file().sync_all()?;
    staged.persist_noclobber(output)?;
    Ok(manifest)
}

/// Build sidecars from the exact input revision used to assemble the HDF.
pub(crate) fn compile_sidecars(
    project: &Path,
    plan: &str,
    expected: &Value,
) -> R<crate::sidecar::Sidecars> {
    let inputs = Inputs::resolve(project, plan)?;
    let before = inputs.manifest()?;
    require_profile(&before)?;
    if &before != expected {
        return Err(invalid("Klawitter input changed before sidecar assembly").into());
    }
    let result = crate::klawitter_sidecars::compile(
        &inputs.project,
        &inputs.plan,
        &inputs.geometry,
        &inputs.geometry_hdf,
        &inputs.unsteady,
    )?;
    if inputs.manifest()? != before {
        return Err(invalid("Klawitter input changed during sidecar assembly").into());
    }
    Ok(result)
}
