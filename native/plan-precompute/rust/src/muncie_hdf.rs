//! Source-to-HDF qualification for the pinned Muncie mixed 1D/2D plans.

use crate::{
    Encoder, R,
    bald_eagle_plan::profile_attrs,
    dataset, group, invalid, invoke_writer, muncie_event, parse_dates,
    source::{ProjectSources, assessment},
    value,
};
use serde_json::{Value, json};
use std::{fs, path::Path};

pub(crate) fn require_profile(sources: &ProjectSources, manifest: &Value) -> R<()> {
    let (plan_hash, geometry_hash, compiled_hash) = match sources.plan_number.as_str() {
        "03" if sources.geometry_number == "02" => (
            "53942d339e33b90d6f05ba472bee4d0b4f4027eb4bc4589c22282a087050a6f9",
            "fb11fb9c1b96437e24da658cc6d51589c566f8baf86ade62e2004c46752fdb7e",
            "bf43b4b9b39e49ccc723c976d4b095846b8598ffcf1d8c857dc00ca54ed7c68e",
        ),
        "04" if sources.geometry_number == "04" => (
            "abeded4ff71f825dce9e18b5ff153cbac0ee511469fdd88021e405c524f26c7f",
            "131e283cbdf7df171f477546948f34b2548306f18c7f57bfc2a3a47c11146884",
            "04370265be7793bfe0196cbd25569aafcfcc1f3c7a1f42d872ad27076d3fd0f7",
        ),
        _ => return Err(invalid("Muncie HDF profile requires p03/g02 or p04/g04").into()),
    };
    if !sources.english || sources.sediment_active || sources.gridded_dss.is_some() {
        return Err(invalid("Muncie HDF profile requires English clear-water inputs").into());
    }
    for (role, hash) in [
        (
            "project",
            "9803bb67c99b34ae4c7dfb2155c6d1e9d4decc55d861a7aa6edb8494d904502a",
        ),
        ("plan", plan_hash),
        ("geometry", geometry_hash),
        ("geometry_hdf", compiled_hash),
        (
            "unsteady",
            "a42fa6da7e73001faffac0d47b5d3a55f52c1a9ee490526a47c0f7901c5b23f7",
        ),
        (
            "projection",
            "3a402af82498dd78b4eff57b731a4815aa55b8a6a66eaee93cb1c7e24fe7fa70",
        ),
    ] {
        if manifest["inputs"][role]["sha256"] != hash {
            return Err(invalid(&format!("unsupported Muncie source revision for {role}")).into());
        }
    }
    Ok(())
}

fn filename(path: &Path) -> R<&str> {
    path.file_name()
        .and_then(|x| x.to_str())
        .ok_or_else(|| invalid("invalid filename").into())
}

pub fn build(sources: &ProjectSources, writer: &Path, destination: &Path) -> R<()> {
    let manifest = sources.manifest()?;
    require_profile(sources, &manifest)?;
    let parent = destination
        .parent()
        .filter(|p| !p.as_os_str().is_empty())
        .unwrap_or_else(|| Path::new("."));
    let name = destination
        .file_name()
        .and_then(|n| n.to_str())
        .ok_or_else(|| invalid("invalid qualification directory"))?;
    let gate = parent.join(format!(".{name}.publish.lock"));
    let lock = fs::OpenOptions::new()
        .write(true)
        .create(true)
        .truncate(false)
        .open(gate)?;
    lock.try_lock()?;
    if destination.exists() {
        return Err(invalid("qualification directory already exists").into());
    }
    let scratch = tempfile::tempdir_in(parent)?;
    let prepared = scratch.path().join("output");
    fs::create_dir(&prepared)?;
    let schema_dir = scratch.path().join("schema");
    invoke_writer(
        writer,
        &[Path::new("export"), &sources.geometry_hdf, &schema_dir],
    )?;
    let mut schema: Value = serde_json::from_slice(&fs::read(schema_dir.join("schema.json"))?)?;
    append(
        &mut Encoder {
            dir: &schema_dir,
            next: 0,
        },
        &mut schema,
        sources,
    )?;
    let schema_path = schema_dir.join("plan.json");
    fs::write(&schema_path, serde_json::to_vec_pretty(&schema)?)?;
    let file_name = sources.solver_names()?[0].clone();
    let hdf = prepared.join(&file_name);
    invoke_writer(writer, &[&schema_path, &hdf])?;
    if sources.manifest()? != manifest {
        return Err(invalid("source inputs changed during compilation").into());
    }
    let mut output = assessment(&hdf)?;
    output["path"] = json!(Path::new(&file_name));
    let report = json!({
        "scope": "source-built temporary HDF only; solver test uses captured native sidecars",
        "source": manifest, "output": output,
    });
    fs::write(
        prepared.join("muncie-hdf-receipt.json"),
        serde_json::to_vec_pretty(&report)?,
    )?;
    fs::rename(prepared, destination)?;
    Ok(())
}

pub(crate) fn append(enc: &mut Encoder<'_>, schema: &mut Value, sources: &ProjectSources) -> R<()> {
    let project = fs::read_to_string(&sources.project)?;
    let plan = fs::read_to_string(&sources.plan)?;
    let geometry = fs::read_to_string(&sources.geometry)?;
    let flow = fs::read_to_string(&sources.unsteady)?;
    let (start, end) = parse_dates(&plan)?;
    let start_label = start.format("%d%b%Y %H:%M:%S").to_string();
    let end_label = end.format("%d%b%Y %H:%M:%S").to_string();
    let window = format!("{start_label} to {end_label}");
    let title = value(&plan, "Plan Title")?;
    let strings = [
        ("Project Title", value(&project, "Proj Title")?),
        (
            "Project Filename",
            sources
                .project
                .to_str()
                .ok_or_else(|| invalid("invalid project path"))?,
        ),
        ("Plan Filename", filename(&sources.plan)?),
        ("Plan Name", title),
        ("Plan Title", title),
        ("Plan ShortID", value(&plan, "Short Identifier")?),
        ("Geometry Filename", filename(&sources.geometry)?),
        ("Geometry Title", value(&geometry, "Geom Title")?),
        ("Flow Filename", filename(&sources.unsteady)?),
        ("Flow Title", value(&flow, "Flow Title")?),
        (
            "Computation Time Step Base",
            value(&plan, "Computation Interval")?,
        ),
        ("Base Output Interval", value(&plan, "Mapping Interval")?),
        ("Simulation Start Time", &start_label),
        ("Simulation End Time", &end_label),
        ("Time Window", &window),
    ];
    let info = strings
        .into_iter()
        .map(|(key, item)| enc.string(key, &[item], false))
        .collect::<R<Vec<_>>>()?;
    let defaults: Value = serde_json::from_str(include_str!("muncie_profile.json"))?;
    let options = profile_attrs(enc, &defaults[&sources.plan_number])?;
    let event = vec![
        enc.string("Completed Successfully", &["True"], false)?,
        enc.string("Date Processed", &["1/1/2000 12:00:00 AM"], false)?,
    ];
    schema["groups"]
        .as_array_mut()
        .ok_or_else(|| invalid("missing groups"))?
        .extend([
            group("/Plan Data", vec![]),
            group("/Plan Data/Plan Information", info),
            group("/Plan Data/Plan Parameters", options),
            group("/Plan Data/Breach Data", vec![]),
            group("/Event Conditions", event),
        ]);

    // Stock p03 and p04 have the same one enabled lateral structure, with
    // different center stations in the boundary sidecar. HDF stores the
    // enabled location, width and side slopes. Guard all source records above.
    let active = plan
        .lines()
        .filter_map(|line| line.strip_prefix("Breach Loc="))
        .map(|value| value.split(',').map(str::trim).collect::<Vec<_>>())
        .filter(|parts| parts.get(3) == Some(&"True"))
        .collect::<Vec<_>>();
    if active.as_slice() != [vec!["White", "Muncie", "13214", "True", ""]] {
        return Err(invalid("unexpected active lateral breach location").into());
    }
    let shape = |values: Vec<usize>| Some(values);
    let fields: Vec<_> = value(&plan, "Breach Geom")?
        .split(',')
        .map(str::trim)
        .collect();
    if fields.len() != 10 {
        return Err(invalid("invalid lateral breach parameters").into());
    }
    let breach = [
        enc.string(
            "/Plan Data/Breach Data/Names",
            &["Lateral Structure|White|Muncie|13214"],
            true,
        )?,
        enc.f32s(
            "/Plan Data/Breach Data/Bottom Widths",
            &[fields[1].parse()?],
            shape(vec![1]),
        )?,
        enc.f32s(
            "/Plan Data/Breach Data/Side Slopes",
            &[fields[3].parse()?, fields[4].parse()?],
            shape(vec![1, 2]),
        )?,
    ];
    schema["datasets"]
        .as_array_mut()
        .ok_or_else(|| invalid("missing datasets"))?
        .extend(breach.into_iter().map(|item| dataset(item, vec![])));
    muncie_event::append(enc, schema, sources, start, end)
}
