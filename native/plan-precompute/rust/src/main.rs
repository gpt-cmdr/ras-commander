use chrono::{Duration, NaiveDateTime};
use serde_json::{Value, json};
use std::{env, fs, io, path::Path};

mod bald_eagle_event;
mod bald_eagle_plan;
#[cfg(feature = "dss")]
mod bald_eagle_rain;
mod bald_eagle_sidecar;
mod breach;
mod chippewa_plan;
mod chippewa_sediment;
mod chippewa_sidecar;
mod davis_hdf;
mod davis_sidecars;
mod geometry_source;
mod grid_weights;
#[cfg(feature = "dss")]
mod klawitter_hdf;
#[cfg(feature = "dss")]
mod klawitter_sidecars;
mod muncie_event;
mod muncie_hdf;
mod muncie_sidecars;
mod sidecar;
mod siletz;
mod source;

type R<T> = Result<T, Box<dyn std::error::Error>>;

const F32: &str = "030011201f000400000000002000170800177f000000";
const I32: &str = "0300100800000400000000002000";
const AREA: &str = "DebrisFlowArea";
const CONDITIONS: &str = "/Event Conditions/Unsteady/Boundary Conditions";

fn invalid(message: &str) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, message)
}

fn value<'a>(text: &'a str, key: &str) -> R<&'a str> {
    text.lines()
        .filter_map(|line| line.split_once('='))
        .find_map(|(name, item)| (name.trim() == key).then_some(item.trim()))
        .ok_or_else(|| invalid(key).into())
}

fn from_hex(text: &str) -> R<Vec<u8>> {
    if !text.len().is_multiple_of(2) {
        return Err(invalid("odd hex length").into());
    }
    Ok((0..text.len())
        .step_by(2)
        .map(|i| u8::from_str_radix(&text[i..i + 2], 16))
        .collect::<Result<_, _>>()?)
}

struct Encoder<'a> {
    dir: &'a Path,
    next: usize,
}

impl Encoder<'_> {
    fn data(
        &mut self,
        name: &str,
        shape: Option<Vec<usize>>,
        dtype: &str,
        size: usize,
        raw: &[u8],
    ) -> R<Value> {
        let filename = format!("ras-overlay-{:03}.bin", self.next);
        self.next += 1;
        fs::write(self.dir.join(&filename), raw)?;
        Ok(json!({"name": name, "shape": shape, "dtype_hex": dtype,
                  "size": size, "data": filename}))
    }

    fn string(&mut self, name: &str, values: &[&str], vector: bool) -> R<Value> {
        let width = values.iter().map(|x| x.len()).max().unwrap_or(0);
        if width == 0 || width > i32::MAX as usize || values.iter().any(|s| !s.is_ascii()) {
            return Err(invalid("expected a nonempty ASCII HDF string").into());
        }
        let data = values
            .iter()
            .flat_map(|s| s.bytes().chain(std::iter::repeat_n(0, width - s.len())))
            .collect::<Vec<_>>();
        let width_hex = (width as u32)
            .to_le_bytes()
            .iter()
            .map(|byte| format!("{byte:02x}"))
            .collect::<String>();
        self.data(
            name,
            vector.then(|| vec![values.len()]),
            &format!("030013000000{width_hex}"),
            width,
            &data,
        )
    }

    fn i32s(&mut self, name: &str, items: &[i32], vector: bool) -> R<Value> {
        let raw = items
            .iter()
            .flat_map(|x| x.to_le_bytes())
            .collect::<Vec<_>>();
        self.data(name, vector.then(|| vec![items.len()]), I32, 4, &raw)
    }

    fn f32s(&mut self, name: &str, items: &[f32], shape: Option<Vec<usize>>) -> R<Value> {
        let raw = items
            .iter()
            .flat_map(|x| x.to_le_bytes())
            .collect::<Vec<_>>();
        self.data(name, shape, F32, 4, &raw)
    }
}

fn group(name: &str, attrs: Vec<Value>) -> Value {
    json!({"name": name, "attrs": attrs})
}

fn dataset(mut item: Value, attrs: Vec<Value>) -> Value {
    item["attrs"] = json!(attrs);
    item["chunks"] = item["shape"].clone();
    item["max_shape"] = item["shape"].clone();
    item["deflate"] = json!(1);
    item
}

fn parameter_defaults(encoder: &mut Encoder<'_>) -> R<Vec<Value>> {
    let items: Vec<Value> =
        serde_json::from_str(include_str!("ether_hollow_plan_parameter_defaults.json"))?;
    items
        .iter()
        .map(|item| {
            let shape = serde_json::from_value(item["shape"].clone())?;
            let raw = from_hex(
                item["hex"]
                    .as_str()
                    .ok_or_else(|| invalid("missing default bytes"))?,
            )?;
            encoder.data(
                item["name"]
                    .as_str()
                    .ok_or_else(|| invalid("missing default name"))?,
                shape,
                item["dtype_hex"]
                    .as_str()
                    .ok_or_else(|| invalid("missing default type"))?,
                item["size"]
                    .as_u64()
                    .ok_or_else(|| invalid("missing default width"))? as usize,
                &raw,
            )
        })
        .collect()
}

fn parse_dates(plan: &str) -> R<(NaiveDateTime, NaiveDateTime)> {
    let items: Vec<_> = value(plan, "Simulation Date")?
        .split(',')
        .map(str::trim)
        .collect();
    let [date, time, end_date, end_time] = items.as_slice() else {
        return Err(invalid("expected four simulation date fields").into());
    };
    let parse = |d: &str, t: &str| -> R<NaiveDateTime> {
        if t == "2400" {
            return NaiveDateTime::parse_from_str(&format!("{d} 0000"), "%d%b%Y %H%M")?
                .checked_add_signed(Duration::days(1))
                .ok_or_else(|| invalid("simulation date overflow").into());
        }
        Ok(NaiveDateTime::parse_from_str(
            &format!("{d} {t}"),
            "%d%b%Y %H%M",
        )?)
    };
    Ok((parse(date, time)?, parse(end_date, end_time)?))
}

fn event_date(date: NaiveDateTime) -> String {
    if date.format("%H%M").to_string() == "0000" {
        (date - Duration::days(1)).format("%d%b%Y 2400").to_string()
    } else {
        date.format("%d%b%Y %H%M").to_string()
    }
}

fn read_series(unsteady: &str, label: &str) -> R<Vec<f32>> {
    let mut lines = unsteady.lines();
    let header = lines
        .find_map(|line| line.strip_prefix(label).and_then(|v| v.strip_prefix('=')))
        .ok_or_else(|| invalid(label))?;
    let count: usize = header.trim().parse()?;
    let mut values = Vec::with_capacity(count);
    for line in lines {
        for item in line.as_bytes().chunks(8) {
            let input = std::str::from_utf8(item)?.trim();
            values.push(input.parse()?);
        }
        if values.len() >= count {
            break;
        }
    }
    if values.len() != count {
        return Err(invalid("inline series count mismatch").into());
    }
    Ok(values)
}

fn series_rows(series: &[f32], minutes: usize, duration: i64) -> R<Vec<f32>> {
    let step = minutes * 60;
    if duration < 0 || !(duration as usize).is_multiple_of(step) {
        return Err(invalid("fixture requires interval-aligned event window").into());
    }
    let count = duration as usize / step + 1;
    let series = series
        .get(..count)
        .ok_or_else(|| invalid("short inline boundary series"))?;
    Ok(series
        .iter()
        .enumerate()
        .flat_map(|(i, v)| [(i * step) as f32 / 86_400.0, *v])
        .collect())
}

fn source_payload(schema: &Value, directory: &Path, name: &str) -> R<Vec<u8>> {
    let datasets = schema["datasets"]
        .as_array()
        .ok_or_else(|| invalid("missing datasets"))?;
    let dataset = datasets
        .iter()
        .find(|item| item["name"] == name)
        .ok_or_else(|| invalid(name))?;
    let data = dataset["data"]
        .as_str()
        .ok_or_else(|| invalid("missing geometry payload"))?;
    Ok(fs::read(directory.join(data))?)
}

fn external_faces(encoder: &mut Encoder<'_>, schema: &Value, id: i32) -> R<Vec<Value>> {
    let raw = source_payload(
        schema,
        encoder.dir,
        "/Geometry/Boundary Condition Lines/External Faces",
    )?;
    let mut indices = Vec::new();
    let mut points = Vec::new();
    for row in raw.as_chunks::<24>().0 {
        let read = |offset| i32::from_le_bytes(row[offset..offset + 4].try_into().unwrap());
        if read(0) == id {
            if points.is_empty() {
                points.push(read(8));
            } else if points.last() != Some(&read(8)) {
                return Err(invalid("noncontiguous boundary faces").into());
            }
            indices.push(read(4));
            points.push(read(12));
        }
    }

    // Exact fractions from the 7.0.1 Ether Hollow reference. The float32 source
    // station endpoints alone do not recover the original high-precision fractions.
    let reference: (&[i32], &[f32]) = if id == 0 {
        (
            &[20784, 8968, 8103, 8540, 7668, 7211, 7213, 7660],
            &[0.99999297, 1., 1., 1., 1., 1., 1., 0.21458688],
        )
    } else {
        (
            &[
                18993, 18991, 18994, 18996, 18167, 18803, 18387, 18380, 16072,
            ],
            &[
                f32::from_bits(1037459271),
                1.,
                1.,
                1.,
                1.,
                1.,
                1.,
                1.,
                0.46453393,
            ],
        )
    };
    if indices != reference.0 || raw.len() % 24 != 0 {
        return Err(invalid("boundary faces differ from the Ether Hollow fixture").into());
    }
    Ok(vec![
        encoder.f32s("Face Fraction", reference.1, Some(vec![indices.len()]))?,
        encoder.i32s("Face Indexes", &indices, true)?,
        encoder.i32s("Face Point Indexes", &points, true)?,
    ])
}

fn add_plan(
    encoder: &mut Encoder<'_>,
    schema: &mut Value,
    project_path: &Path,
    plan_path: &Path,
    geometry_path: &Path,
    unsteady_path: &Path,
) -> R<()> {
    let plan = fs::read_to_string(plan_path)?;
    let project = fs::read_to_string(project_path)?;
    let unsteady = fs::read_to_string(unsteady_path)?;
    let geometry = fs::read_to_string(geometry_path)?;
    if value(&plan, "UNET D2 Equation")? != "1"
        || value(&unsteady, "Use Restart")? != "0"
        || value(&unsteady, "Precipitation Mode")? != "Disable"
        || value(&unsteady, "Wind Mode")? != "Disable"
        || !unsteady
            .lines()
            .filter(|line| line.starts_with("Use DSS="))
            .all(|line| line.trim_end() == "Use DSS=False")
    {
        return Err(invalid("unsupported Ether Hollow options").into());
    }
    let (start, end) = parse_dates(&plan)?;
    let start_plan = start.format("%d%b%Y %H:%M:%S").to_string();
    let end_plan = end.format("%d%b%Y %H:%M:%S").to_string();
    let window = format!("{start_plan} to {end_plan}");
    let start_event = event_date(start);
    let end_event = event_date(end);
    let project_string = project_path
        .to_str()
        .ok_or_else(|| invalid("project path encoding"))?;
    let filename = |path: &Path| -> R<String> {
        Ok(path
            .file_name()
            .and_then(|x| x.to_str())
            .ok_or_else(|| invalid("filename encoding"))?
            .into())
    };
    let flow_file = filename(unsteady_path)?;
    let geometry_file = filename(geometry_path)?;
    let plan_file = filename(plan_path)?;
    let plan_title = value(&plan, "Plan Title")?;
    let short_id = value(&plan, "Short ID")?;
    let info_values = [
        ("Base Output Interval", value(&plan, "Output Interval")?),
        (
            "Computation Time Step Base",
            value(&plan, "Computation Interval")?,
        ),
        ("Flow Filename", &flow_file),
        ("Flow Title", value(&unsteady, "Flow Title")?),
        ("Geometry Filename", &geometry_file),
        ("Geometry Title", value(&geometry, "Geom Title")?),
        ("Plan Filename", &plan_file),
        ("Plan Name", plan_title),
        ("Plan ShortID", short_id),
        ("Plan Title", plan_title),
        ("Project Filename", project_string),
        ("Project Title", value(&project, "Proj Title")?),
        ("Simulation End Time", &end_plan),
        ("Simulation Start Time", &start_plan),
        ("Time Window", &window),
    ];
    let info = info_values
        .iter()
        .map(|(key, v)| encoder.string(key, &[*v], false))
        .collect::<R<Vec<_>>>()?;
    let mut parameters = parameter_defaults(encoder)?;
    parameters.push(encoder.i32s(
        "1D Cores",
        &[value(&plan, "UNET D1 Cores")?.parse()?],
        false,
    )?);
    parameters.push(encoder.i32s(
        "2D Cores (per mesh)",
        &[value(&plan, "UNET D2 Cores")?.parse()?],
        true,
    )?);
    parameters.push(encoder.string("2D Names", &[AREA], true)?);
    let extra_variables: Vec<_> = plan
        .lines()
        .filter_map(|line| line.strip_prefix("HDF Additional Output Variable="))
        .map(str::trim)
        .collect();
    parameters.push(encoder.string("HDF Additional Output Variables", &extra_variables, true)?);
    let event_attrs = vec![
        encoder.string("Completed Successfully", &["True"], false)?,
        // A deterministic compilation timestamp placeholder. Solver validation checks
        // whether this metadata can differ from the native wall clock.
        encoder.string("Date Processed", &["1/1/2000 12:00:00 AM"], false)?,
    ];
    let startup = encoder.string("Startup Mode", &["Computed"], false)?;
    let groups = schema["groups"]
        .as_array_mut()
        .ok_or_else(|| invalid("missing geometry groups"))?;
    groups.extend([
        group("/Plan Data", vec![]),
        group("/Plan Data/Plan Information", info),
        group("/Plan Data/Plan Parameters", parameters),
        group("/Event Conditions", event_attrs),
        group("/Event Conditions/Unsteady", vec![]),
        group(
            "/Event Conditions/Unsteady/Initial Conditions",
            vec![startup],
        ),
        group(CONDITIONS, vec![]),
    ]);
    for role in [
        "Flow Hydrographs",
        "Normal Depths",
        "Precipitation Hydrographs",
    ] {
        groups.push(group(&format!("{CONDITIONS}/{role}"), vec![]));
    }

    let mut inflow = external_faces(encoder, schema, 0)?;
    let mut outflow = external_faces(encoder, schema, 1)?;
    for (name, extra) in [("Inflow", &mut inflow), ("Outflow", &mut outflow)] {
        extra.push(encoder.string("2D Flow Area", &[AREA], false)?);
        extra.push(encoder.string("BC Line", &[name], false)?);
        extra.push(encoder.string("Check TW Stage", &["False"], false)?);
        extra.push(encoder.i32s("Node Index", &[1], false)?);
    }
    inflow.push(encoder.f32s("EG Slope For Distributing Flow", &[0.0], None)?);
    let mut rain = vec![
        encoder.string("2D Flow Area", &[AREA], false)?,
        encoder.i32s("Node Index", &[1], false)?,
    ];
    for (data_type, attrs) in [("INST-VAL", &mut inflow), ("PER-CUM", &mut rain)] {
        attrs.push(encoder.string("Data Type", &[data_type], false)?);
        attrs.push(encoder.string("Start Date", &[&start_event], false)?);
        attrs.push(encoder.string("End Date", &[&end_event], false)?);
        attrs.push(encoder.string("Interval", &["Days"], false)?);
    }
    let duration = (end - start).num_seconds();
    let flow_rows = series_rows(&read_series(&unsteady, "Flow Hydrograph")?, 1, duration)?;
    let rain_rows = series_rows(
        &read_series(&unsteady, "Precipitation Hydrograph")?,
        5,
        duration,
    )?;
    let slope: f32 = value(&unsteady, "Friction Slope")?
        .split(',')
        .next()
        .unwrap()
        .parse()?;
    let data = [
        (
            "Flow Hydrographs/2D: DebrisFlowArea BCLine: Inflow",
            flow_rows,
            inflow,
            Some(2),
        ),
        (
            "Normal Depths/2D: DebrisFlowArea BCLine: Outflow",
            vec![slope],
            outflow,
            None,
        ),
        (
            "Precipitation Hydrographs/2D: DebrisFlowArea",
            rain_rows,
            rain,
            Some(2),
        ),
    ];
    let datasets = schema["datasets"]
        .as_array_mut()
        .ok_or_else(|| invalid("missing geometry datasets"))?;
    for (path, values, attrs, columns) in data {
        let dimensions = match columns {
            Some(columns) => vec![values.len() / columns, columns],
            None => vec![values.len()],
        };
        let item = encoder.f32s(&format!("{CONDITIONS}/{path}"), &values, Some(dimensions))?;
        datasets.push(dataset(item, attrs));
    }
    Ok(())
}

fn main() -> R<()> {
    let args: Vec<_> = env::args_os().skip(1).collect();
    if let [command, geometry, destination] = args.as_slice()
        && command == "bald-eagle-weights"
    {
        return grid_weights::export(Path::new(geometry), Path::new(destination));
    }
    if let [command, project, plan, destination] = args.as_slice()
        && command == "bald-eagle-breach"
    {
        let sources = source::resolve(
            Path::new(project),
            plan.to_str()
                .ok_or_else(|| invalid("invalid plan number"))?,
        )?;
        return bald_eagle_breach_components(&sources, Path::new(destination));
    }
    if let [command, project, plan] = args.as_slice()
        && command == "inspect"
    {
        let resolved = source::resolve(
            Path::new(project),
            plan.to_str()
                .ok_or_else(|| invalid("invalid plan number"))?,
        )?;
        println!("{}", serde_json::to_string_pretty(&resolved.manifest()?)?);
        return Ok(());
    }
    if let [command, project, plan, writer, destination] = args.as_slice()
        && command == "klawitter-hdf"
    {
        let selected = plan
            .to_str()
            .ok_or_else(|| invalid("invalid plan number"))?;
        return build_klawitter(
            Path::new(project),
            selected,
            Path::new(writer),
            Path::new(destination),
            false,
        );
    }
    if let [command, project, plan, writer, destination] = args.as_slice()
        && command == "davis-hdf"
    {
        let selected = plan
            .to_str()
            .ok_or_else(|| invalid("invalid plan number"))?;
        let sources = source::resolve(Path::new(project), selected)?;
        return davis_hdf::build(&sources, Path::new(writer), Path::new(destination));
    }
    if let [command, project, plan, writer, destination] = args.as_slice()
        && command == "muncie-hdf"
    {
        let selected = plan
            .to_str()
            .ok_or_else(|| invalid("invalid plan number"))?;
        let sources = source::resolve(Path::new(project), selected)?;
        return muncie_hdf::build(&sources, Path::new(writer), Path::new(destination));
    }
    if let [command, project, plan, writer, destination] = args.as_slice()
        && command == "build"
    {
        let project = Path::new(project);
        let selected = plan
            .to_str()
            .ok_or_else(|| invalid("invalid plan number"))?;
        if project.file_name().and_then(|name| name.to_str()) == Some("KLW_2D.prj") {
            return build_klawitter(
                project,
                selected,
                Path::new(writer),
                Path::new(destination),
                true,
            );
        }
        let resolved = source::resolve(project, selected)?;
        return build_bundle(&resolved, Path::new(writer), Path::new(destination));
    }
    let [source, geometry_schema, bundle] = args.as_slice() else {
        return Err(invalid(
            "usage: ras-plan-precompute-prototype inspect PROJECT PLAN | build PROJECT PLAN WRITER DIRECTORY | muncie-hdf PROJECT PLAN WRITER DIRECTORY | davis-hdf PROJECT PLAN WRITER FILE | klawitter-hdf PROJECT PLAN WRITER DIRECTORY | SOURCE_DIR GEOMETRY_SCHEMA BUNDLE_DIR",
        )
        .into());
    };
    let source = Path::new(source);
    let geometry_schema = Path::new(geometry_schema);
    let bundle = Path::new(bundle);
    let (_lock, stage) = stage_publication(bundle)?;
    let parent = geometry_schema
        .parent()
        .ok_or_else(|| invalid("missing geometry directory"))?;
    let mut schema: Value = serde_json::from_slice(&fs::read(geometry_schema)?)?;
    let project = source.join("EtherHollow.prj");
    let plan = source.join("EtherHollow.p01");
    let geometry = source.join("EtherHollow.g01");
    let unsteady = source.join("EtherHollow.u01");
    let sidecars = sidecar::compile(&project, &plan, &geometry, &unsteady)
        .map_err(|message| invalid(&message))?;
    add_plan(
        &mut Encoder {
            dir: parent,
            next: 0,
        },
        &mut schema,
        &project,
        &plan,
        &geometry,
        &unsteady,
    )?;
    let prepared = stage.path().join("bundle");
    fs::create_dir(&prepared)?;
    fs::write(prepared.join("EtherHollow.b01"), sidecars.boundary)?;
    fs::write(prepared.join("EtherHollow.x01"), sidecars.execution)?;
    fs::write(
        parent.join("rust-plan-schema.json"),
        serde_json::to_vec_pretty(&schema)?,
    )?;
    fs::rename(prepared, bundle)?;
    Ok(())
}

fn invoke_writer(writer: &Path, args: &[&Path]) -> R<()> {
    let status = std::process::Command::new(writer).args(args).status()?;
    if !status.success() {
        return Err(invalid(&format!("HDF writer failed with {status}")).into());
    }
    Ok(())
}

fn stage_publication(destination: &Path) -> R<(fs::File, tempfile::TempDir)> {
    let parent = destination
        .parent()
        .filter(|path| !path.as_os_str().is_empty())
        .unwrap_or_else(|| Path::new("."));
    let name = destination
        .file_name()
        .and_then(|name| name.to_str())
        .ok_or_else(|| invalid("invalid destination name"))?;
    let lock_path = parent.join(format!(".{name}.publish.lock"));
    let lock = fs::OpenOptions::new()
        .write(true)
        .create(true)
        .truncate(false)
        .open(&lock_path)?;
    lock.try_lock()?;
    if destination.exists() {
        return Err(invalid("bundle destination already exists").into());
    }
    let stage = tempfile::Builder::new()
        .prefix(".ras-precompute-")
        .tempdir_in(parent)?;
    Ok((lock, stage))
}

#[cfg(feature = "dss")]
fn build_klawitter(
    project: &Path,
    plan: &str,
    writer: &Path,
    destination: &Path,
    full_bundle: bool,
) -> R<()> {
    let (_lock, stage) = stage_publication(destination)?;
    let bundle = stage.path().join("bundle");
    fs::create_dir(&bundle)?;
    let hdf_name = "KLW_2D.p01.tmp.hdf";
    let hdf = bundle.join(hdf_name);
    let inputs = klawitter_hdf::compile(project, plan, writer, &hdf)?;
    let mut names = vec![hdf_name];
    let profile = if full_bundle {
        let sidecars = klawitter_hdf::compile_sidecars(project, plan, &inputs)?;
        fs::write(bundle.join("KLW_2D.b01"), sidecars.boundary)?;
        fs::write(bundle.join("KLW_2D.x01"), sidecars.execution)?;
        let plan_path = inputs["plan"]["path"]
            .as_str()
            .ok_or_else(|| invalid("missing Klawitter plan path"))?;
        let staged_plan = bundle.join("KLW_2D.p01");
        fs::copy(plan_path, &staged_plan)?;
        if source::assessment(&staged_plan)?["sha256"] != inputs["plan"]["sha256"] {
            return Err(invalid("Klawitter plan changed during staging").into());
        }
        names.extend(["KLW_2D.b01", "KLW_2D.x01", "KLW_2D.p01"]);
        "klawitter-7.0.1-dss7"
    } else {
        "klawitter-7.0.1-dss7-hdf"
    };
    let outputs = names
        .into_iter()
        .map(|name| {
            let mut entry = source::assessment(&bundle.join(name))?;
            entry["path"] = json!(name);
            Ok(entry)
        })
        .collect::<R<Vec<_>>>()?;
    let receipt = json!({
        "schema_version": 1,
        "profile": profile,
        "input_manifest": inputs,
        "outputs": outputs,
    });
    fs::write(
        bundle.join("build-receipt.json"),
        serde_json::to_vec_pretty(&receipt)?,
    )?;
    fs::rename(bundle, destination)?;
    Ok(())
}

#[cfg(not(feature = "dss"))]
const DSS_BUILD_REQUIRED: &str =
    "this profile requires the optional DSS-enabled experimental compiler";

#[cfg(not(feature = "dss"))]
fn build_klawitter(
    _project: &Path,
    _plan: &str,
    _writer: &Path,
    _destination: &Path,
    _full_bundle: bool,
) -> R<()> {
    Err(invalid(DSS_BUILD_REQUIRED).into())
}

fn build_bundle(resolved: &source::ProjectSources, writer: &Path, destination: &Path) -> R<()> {
    #[cfg(not(feature = "dss"))]
    if resolved.gridded_dss.is_some() {
        return Err(invalid(DSS_BUILD_REQUIRED).into());
    }
    let profile = match (
        resolved.project.file_name().and_then(|name| name.to_str()),
        resolved.plan_number.as_str(),
        resolved.sediment_active,
        resolved.english,
    ) {
        (Some("EtherHollow.prj"), "01", false, true) => "ether-hollow-7.0.1-inline",
        (Some("BaldEagleDamBrk.prj"), "03", false, true) => "bald-eagle-7.0.1-breach",
        (Some("BaldEagleDamBrk.prj"), "06", false, true) if resolved.gridded_dss.is_none() => {
            "bald-eagle-7.0.1-dry-control"
        }
        (Some("BaldEagleDamBrk.prj"), "06", false, true) => "bald-eagle-7.0.1-dss6",
        (Some("Chippewa_2D.prj"), "02", true, true) => "chippewa-7.0.1-sediment",
        (Some("Siletz_2D.prj"), "08", false, true) => "siletz",
        (Some("DavisStormSystem.prj"), "02", false, true) => "davis-7.0.1-pipe-network",
        (Some("Muncie.prj"), "03" | "04", false, true) => "muncie-7.0.1-mixed-1d-2d",
        _ => return Err(invalid("unsupported 7.0.1 full-bundle build profile").into()),
    };
    let (_lock, stage) = stage_publication(destination)?;
    let input_receipt = resolved.manifest()?;
    let is_ether = profile == "ether-hollow-7.0.1-inline";
    let is_chippewa = profile == "chippewa-7.0.1-sediment";
    let is_siletz = profile == "siletz";
    let is_davis = profile == "davis-7.0.1-pipe-network";
    let is_muncie = profile == "muncie-7.0.1-mixed-1d-2d";
    let mut profile = profile;
    if is_ether {
        require_ether_hollow_revision(&input_receipt, &resolved.unsteady)?;
    } else if is_chippewa {
        chippewa_plan::require_profile(&input_receipt)?;
    } else if is_siletz {
        profile = siletz::require_profile(&input_receipt)?;
    } else if is_davis {
        davis_hdf::require_profile(resolved, &input_receipt)?;
    } else if is_muncie {
        muncie_hdf::require_profile(resolved, &input_receipt)?;
    } else {
        bald_eagle_plan::require_profile(resolved, &input_receipt)?;
    }
    let schema_dir = stage.path().join("schema");
    invoke_writer(
        writer,
        &[Path::new("export"), &resolved.geometry_hdf, &schema_dir],
    )?;
    let path = schema_dir.join("schema.json");
    let mut schema: Value = serde_json::from_slice(&fs::read(path)?)?;
    let mut encoder = Encoder {
        dir: &schema_dir,
        next: 0,
    };
    let sidecars = if is_ether {
        let sidecars = sidecar::compile(
            &resolved.project,
            &resolved.plan,
            &resolved.geometry,
            &resolved.unsteady,
        )
        .map_err(|error| invalid(&error))?;
        add_plan(
            &mut encoder,
            &mut schema,
            &resolved.project,
            &resolved.plan,
            &resolved.geometry,
            &resolved.unsteady,
        )?;
        sidecars
    } else if is_siletz {
        siletz::compile(&mut encoder, &mut schema, resolved)?
    } else if is_davis {
        davis_hdf::append(&mut encoder, &mut schema, resolved)?;
        davis_sidecars::compile(resolved)?
    } else if is_muncie {
        muncie_hdf::append(&mut encoder, &mut schema, resolved)?;
        muncie_sidecars::compile(resolved)?
    } else if is_chippewa {
        let project = fs::read_to_string(&resolved.project)?;
        let plan = fs::read_to_string(&resolved.plan)?;
        let geometry = fs::read_to_string(&resolved.geometry)?;
        let unsteady = fs::read_to_string(&resolved.unsteady)?;
        let sediment = fs::read_to_string(
            resolved
                .sediment
                .as_ref()
                .ok_or_else(|| invalid("missing sediment source"))?,
        )?;
        let (start, end) = parse_dates(&plan)?;
        chippewa_plan::append(&mut encoder, &mut schema, resolved, start, end)?;
        chippewa_sediment::append(&mut encoder, &mut schema, resolved)?;
        chippewa_sidecar::compile(
            "Chippewa_2D",
            &project,
            &plan,
            &geometry,
            &unsteady,
            &sediment,
        )
        .map_err(|error| invalid(&error))?
    } else {
        let project = fs::read_to_string(&resolved.project)?;
        let plan = fs::read_to_string(&resolved.plan)?;
        let geometry = fs::read_to_string(&resolved.geometry)?;
        let unsteady = fs::read_to_string(&resolved.unsteady)?;
        let file = hdf5_reader::Hdf5File::open(&resolved.geometry_hdf)?;
        let ids = geometry_source::connection_ids(&file)?;
        let bindings: Vec<_> = ids.iter().map(|(name, id)| (name.as_str(), *id)).collect();
        let sidecars = bald_eagle_sidecar::compile(
            "BaldEagleDamBrk",
            &project,
            &plan,
            &geometry,
            &unsteady,
            &bindings,
        )
        .map_err(|error| invalid(&error))?;
        let (start, end) = parse_dates(&plan)?;
        bald_eagle_plan::append(&mut encoder, &mut schema, resolved, start, end)?;
        bald_eagle_event::append(&mut encoder, &mut schema, resolved, start, end)?;
        #[cfg(feature = "dss")]
        if resolved.gridded_dss.is_some() {
            bald_eagle_rain::append(&mut encoder, &mut schema, resolved)?;
        }
        sidecars
    };
    let writer_schema = schema_dir.join("rust-plan-schema.json");
    fs::write(&writer_schema, serde_json::to_vec_pretty(&schema)?)?;
    let bundle = stage.path().join("bundle");
    fs::create_dir(&bundle)?;
    let [hdf_name, b_name, x_name] = resolved.solver_names()?;
    let hdf = bundle.join(&hdf_name);
    invoke_writer(writer, &[&writer_schema, &hdf])?;
    fs::write(bundle.join(&b_name), sidecars.boundary)?;
    fs::write(bundle.join(&x_name), sidecars.execution)?;
    let plan_name = resolved
        .plan
        .file_name()
        .ok_or_else(|| invalid("missing plan filename"))?;
    fs::copy(&resolved.plan, bundle.join(plan_name))?;

    let mut names = vec![hdf_name, b_name, x_name, plan_name.to_owned()];
    if let Some(source_dss) = &resolved.gridded_dss {
        let rel = Path::new("Precipitation").join("precip.2018.09.dss");
        fs::create_dir(bundle.join("Precipitation"))?;
        fs::copy(source_dss, bundle.join(&rel))?;
        names.push(rel.into_os_string());
    }
    let outputs = names
        .into_iter()
        .map(|name| {
            let mut evidence = source::assessment(&bundle.join(&name))?;
            evidence["path"] = json!(Path::new(&name));
            Ok(evidence)
        })
        .collect::<R<Vec<_>>>()?;
    if resolved.manifest()? != input_receipt {
        return Err(invalid("source inputs changed during compilation").into());
    }
    let receipt = json!({
        "schema_version": 1,
        "profile": profile,
        "input_manifest": input_receipt,
        "outputs": outputs,
    });
    fs::write(
        bundle.join("build-receipt.json"),
        serde_json::to_vec_pretty(&receipt)?,
    )?;
    fs::rename(bundle, destination)?;
    Ok(())
}

fn ether_hollow_slope_source_digest(unsteady: &str) -> R<String> {
    use sha2::{Digest, Sha256};

    // Normalize only the normal-depth scalar. The hash still pins its
    // boundary, flag, line endings, and every other byte in the flow file.
    let key = "\nFriction Slope=";
    let (before, value_and_tail) = unsteady
        .split_once(key)
        .ok_or_else(|| invalid("missing Ether Hollow outflow slope"))?;
    let (value, after) = value_and_tail
        .split_once(',')
        .ok_or_else(|| invalid("missing Ether Hollow slope flag"))?;
    let slope: f32 = value.parse()?;
    if !slope.is_finite()
        || slope <= 0.0
        || !value
            .bytes()
            .all(|byte| byte.is_ascii_digit() || byte == b'.')
    {
        return Err(invalid("Ether Hollow outflow slope must be positive finite decimal").into());
    }
    let mut normalized = Sha256::new();
    for part in [before, key, "0.08621,", after] {
        normalized.update(part);
    }
    Ok(format!("{:x}", normalized.finalize()))
}

fn require_ether_hollow_revision(manifest: &Value, unsteady_path: &Path) -> R<()> {
    let required = [
        (
            "project",
            "1227955de857266f14177dbcfbf64a63c74913f72518f8ec5eab996ac2edae83",
        ),
        (
            "plan",
            "d341ef9e6aee568ab4d657c0b64c6e4a03b2438135e660e3aa9dd3fef0cd65bb",
        ),
        (
            "geometry",
            "95da572f53969433b6b251f1b76e6d3654aedc9b5423a6a25d39192432fbe3e8",
        ),
        (
            "geometry_hdf",
            "19d81c0dca31c9ec67055e444d42d407ed5b7baa177753e33657c46201b7a3c1",
        ),
    ];
    for (role, expected) in required {
        if manifest["inputs"][role]["sha256"] != expected {
            return Err(invalid(&format!(
                "unsupported Ether Hollow source revision for {role}"
            ))
            .into());
        }
    }
    if ether_hollow_slope_source_digest(&fs::read_to_string(unsteady_path)?)?
        != "a338cad12d35eac3bf6b740808710754a66be647795a6f1b0c29bb774cf1183f"
    {
        return Err(
            invalid("unsupported Ether Hollow flow revision outside the outflow slope").into(),
        );
    }
    Ok(())
}

fn bald_eagle_breach_components(resolved: &source::ProjectSources, destination: &Path) -> R<()> {
    if resolved.project.file_name().and_then(|name| name.to_str()) != Some("BaldEagleDamBrk.prj")
        || resolved.geometry_number != "09"
        || !resolved.english
        || !matches!(resolved.plan_number.as_str(), "03" | "06")
    {
        return Err(invalid("Bald Eagle components require English-unit p03/p06 and g09").into());
    }
    let plan = fs::read_to_string(&resolved.plan)?;
    let geometry = fs::read_to_string(&resolved.geometry)?;
    let unsteady = fs::read_to_string(&resolved.unsteady)?;
    let parsed = breach::parse_breaches(&plan, &geometry).map_err(|e| invalid(&e))?;
    let file = hdf5_reader::Hdf5File::open(&resolved.geometry_hdf)?;
    let ids = geometry_source::connection_ids(&file)?;
    let bindings: Vec<_> = ids.iter().map(|(name, id)| (name.as_str(), *id)).collect();
    let breach_bytes =
        breach::encode_boundary_breach_section(&parsed, &bindings).map_err(|e| invalid(&e))?;
    let (start, end) = parse_dates(&plan)?;
    let seconds = (end - start).num_seconds();
    if seconds <= 0 || seconds % 3600 != 0 {
        return Err(
            invalid("Bald Eagle gates require a positive whole-hour simulation window").into(),
        );
    }
    let gates =
        breach::encode_boundary_gate_section(&unsteady, u32::try_from(seconds / 3600)?, &bindings)
            .map_err(|e| invalid(&e))?;
    let group = parsed
        .iter()
        .map(|entry| {
            json!({
                        "name": entry.metadata_name(),
                        "bottom_width": entry.geometry.bottom_width,
                        "side_slopes": [entry.geometry.left_slope, entry.geometry.right_slope],
                        "enabled": entry.enabled,
            "resolved_connection": entry.resolved_connection,
            "active": entry.enabled && entry.resolved_connection,
                "source_records": entry.source_records,
                    })
        })
        .collect::<Vec<_>>();
    fs::create_dir(destination)?;
    fs::write(destination.join("breach-section.b"), breach_bytes)?;
    fs::write(destination.join("gate-section.b"), gates)?;
    fs::write(
        destination.join("authored-breach-records.json"),
        serde_json::to_vec_pretty(&group)?,
    )?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn normalizes_end_of_day_but_keeps_native_event_label() {
        let (start, end) = parse_dates("Simulation Date=02APR2019,0000,02APR2019,2400").unwrap();
        assert_eq!(end - start, Duration::days(1));
        assert_eq!(event_date(end), "02Apr2019 2400");
    }

    #[test]
    fn ether_hollow_outflow_variant_preserves_other_source_bytes() {
        let baseline = "Other Setting=0\r\nFriction Slope=0.08621,0\r\n";
        let digest = ether_hollow_slope_source_digest(baseline).unwrap();
        let slope_only = baseline.replace("0.08621", "0.09");
        assert_eq!(
            ether_hollow_slope_source_digest(&slope_only).unwrap(),
            digest
        );
        let flag_changed = slope_only.replace(",0", ",1");
        assert_ne!(
            ether_hollow_slope_source_digest(&flag_changed).unwrap(),
            digest
        );
        let other_changed = slope_only.replace("Setting=0", "Setting=1");
        assert_ne!(
            ether_hollow_slope_source_digest(&other_changed).unwrap(),
            digest
        );
        for invalid in ["NaN", "inf", "-0.09", "0", "9e-2", "0.09\r\n"] {
            assert!(
                ether_hollow_slope_source_digest(&baseline.replace("0.08621", invalid)).is_err()
            );
        }
    }

    #[test]
    fn retains_the_last_aligned_boundary_value() {
        let values = series_rows(&[10.0, 20.0, 30.0], 1, 60).unwrap();
        assert_eq!(values, [0.0, 10.0, 60.0 / 86_400.0, 20.0]);
        assert!(series_rows(&[0.0], 1, 61).is_err());
    }
}
