//! Fixed-width legacy records for the pinned 7.0.1 Davis and Klawitter fixtures.
//!
//! The two-dimensional event conditions and pipe hydraulics are carried by
//! the plan HDF. The legacy boundary file drives a synthetic reach. Those
//! synthetic flows and defaults are versioned profile values.

use crate::{
    R, davis_hdf, event_date,
    geometry_source::{compound, trim_field},
    invalid, parse_dates,
    sidecar::Sidecars,
    source::ProjectSources,
    value,
};
use hdf5_reader::{Dataset, Hdf5File};
use std::{fs, path::Path};

const RELEASE: &str = "HEC-RAS 7.0.1 June 2026";
const PREPROCESS: &str = "/Geometry/GeomPreprocess";

struct Table {
    dataset: Dataset,
    bytes: Vec<u8>,
    width: usize,
}

impl Table {
    fn read(file: &Hdf5File, name: &str) -> R<Self> {
        let dataset = file.dataset(name)?;
        let width = dataset.raw_element_size()?;
        let bytes = dataset.read_raw_bytes()?;
        if width == 0 || !bytes.len().is_multiple_of(width) {
            return Err(invalid(&format!("inconsistent Davis geometry table {name}")).into());
        }
        Ok(Self {
            dataset,
            bytes,
            width,
        })
    }

    fn field(&self, row: usize, field: &str) -> R<&str> {
        let (_, index, width) = compound(&self.dataset, field)?;
        let row = self
            .bytes
            .chunks_exact(self.width)
            .nth(row)
            .ok_or_else(|| invalid("Davis geometry row out of range"))?;
        trim_field(&row[index..index + width])
    }

    fn len(&self) -> usize {
        self.bytes.len() / self.width
    }
}

fn numeric(raw: &str) -> R<String> {
    let value: f64 = raw.parse()?;
    if !value.is_finite() || raw.len() > 8 {
        return Err(invalid("Davis sidecar number exceeds its fixed-width field").into());
    }
    if value == 0.0 {
        return Ok("0".to_owned());
    }
    Ok(match raw.strip_prefix("0.") {
        Some(fraction) => format!(".{fraction}"),
        None => raw.to_owned(),
    })
}

fn plan_number(plan: &str, key: &str) -> R<String> {
    numeric(value(plan, key)?)
}

fn serialize(lines: Vec<String>) -> Vec<u8> {
    (lines.join("\r\n") + "\r\n").into_bytes()
}

fn boundary(
    project_title: &str,
    project_name: &str,
    plan: &str,
    nodes: &Table,
    reach_start: usize,
    area_count: usize,
    hydrograph_count: usize,
) -> R<Vec<u8>> {
    let title = value(plan, "Plan Title")?;
    let short = value(plan, "Short Identifier")?;
    let compute = value(plan, "Computation Interval")?;
    let profile = value(plan, "Instantaneous Interval")?;
    let hydrograph = value(plan, "Output Interval")?;
    let (start, end) = parse_dates(plan)?;
    let river = nodes.field(reach_start - 1, "River")?;
    let reach = nodes.field(reach_start - 1, "Reach")?;
    let station = nodes.field(reach_start - 1, "Station")?;
    let theta = plan_number(plan, "UNET Theta")?;
    let theta_warmup = plan_number(plan, "UNET Theta Warmup")?;
    let friction = plan_number(plan, "Unsteady Friction Slope Method")?;
    let iterations = plan_number(plan, "UNET MxIter")?;
    let unimproved = plan_number(plan, "UNET Max Iter WO Improvement")?;
    let warmup_steps = plan_number(plan, "UNET MaxInSteps")?;
    let abort_z = plan_number(plan, "UNET DZMax Abort")?;
    let dz = plan_number(plan, "UNET ZTol")?;
    let dzsa = plan_number(plan, "UNET ZSATol")?;
    let weir = plan_number(plan, "UNET WFStab")?;
    let spillway = plan_number(plan, "UNET SFStab")?;
    let dss = plan_number(plan, "UNET DSS MLevel")?;
    let froude_power = plan_number(plan, "UNET Froude Power")?;
    let froude_limit = plan_number(plan, "UNET Froude Limit")?;
    let warmup_interval = plan_number(plan, "UNET DtIC")?;
    let mut lines = [
        RELEASE,
        "       1       1       0       0",
        "       0       0",
        "       F",
        "       1",
        "Initial Conditions Flow Information",
        "       1        Initial Profile",
        &format!(" 3.1E+38{reach_start:>8}"),
        "Flow and Seasonal Roughness Flag (plan)",
        "       F       F",
        "       2       0       0",
        // Synthetic reach closure slope. The real DS Normal 0.003 slope is
        // stored under /Event Conditions in the plan HDF.
        "       3       0    .001",
    ]
    .map(str::to_owned)
    .to_vec();
    // One unset initial elevation per authored storage area. The remaining
    // positional values are stable for this pinned synthetic-reach profile.
    lines.extend(std::iter::repeat_n(" 3.1E+38".to_owned(), area_count));
    lines.extend([
        "       1       1       0       0",
        "       0       0",
        "       F",
        "Project Title, Plan Title and Plan ShortID",
        project_title,
        title,
        &format!("{short:<64}"),
        "Job Control Information",
        &format!("  Computation Interval  = {compute}"),
        &format!("  Warmup Interval       =  {warmup_interval} "),
        &format!("  Instantaneous Profile = {profile}"),
        &format!("  Hydrograph Interval   = {hydrograph}"),
        &format!("  Theta Simulation      = {theta:>8}"),
        &format!("  Theta Warmup          = {theta_warmup:>8}"),
        &format!("  Friction Slope Method = {friction:>8}"),
        &format!("  Maximum Iterations    = {iterations:>8}"),
        &format!("  Max Iter WOImprovement= {unimproved:>8}"),
        &format!("  Number Warmup Steps   = {warmup_steps:>8}"),
        &format!("  Abort DZ Tolerance    = {abort_z:>8}"),
        &format!("  DZ Tolerance          = {dz:>8}"),
        &format!("  DZSA Tolerance        = {dzsa:>8}"),
        "  DQ Tolerance          =  3.1E+38",
        &format!("  Weir Flow Stability   = {weir:>8}"),
        &format!("  Spillway Stability    = {spillway:>8}"),
        "  Write Restart File    =        F       F",
        "  Echo Input TS         =        F",
        "  Echo Parameters       =        F",
        "  Echo Output TS        =        F",
        &format!("  DSS Message Level     = {dss:>8}"),
        "  Write HDF5 File       =        T",
        "  Write DSS File        =        T",
        &format!("{project_name}.dss"),
        "Computational Time Window",
        &format!("  Start Date/Time       = {}", event_date(start)),
        &format!("  End Date/Time         = {}", event_date(end)),
        "Initial Conditions (use restart file?)",
        "       F",
        "Log File Information",
        "       T-3.4E+38 3.4E+38",
        "Computation Level Output",
        &format!("       F-3.4E+38 3.4E+38       F       F       F       F       F       F       F       F       F{hydrograph:>8}"),
        "Mixed Flow - Acceleration term reduction based on Froude number",
        &format!("       F{froude_power:>8}{froude_limit:>8}       1"),
        "Number of Gate Groups and Internal Boundaries with Gates",
        "       0       0       0       0",
        "Breach Data",
        "       0",
        "Hydrograph Data",
        &format!("{hydrograph_count:>8}"),
        "       F       F       T       F       F               F",
        &format!("Upstream Flow Hydrograph - River: {river}  Reach: {reach}  RS: {station}"),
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
    ].map(str::to_owned));
    Ok(serialize(lines))
}

fn area_records(geometry: &str) -> R<Vec<String>> {
    let mut lines = Vec::new();
    for area in geometry.split("\nStorage Area=").skip(1) {
        let name = area
            .split_once(',')
            .ok_or_else(|| invalid("missing Davis area name"))?
            .0
            .trim();
        let count = value(area, "Storage Area Surface Line")?.parse::<usize>()?;
        if value(area, "Storage Area Is2D")? != "-1" || name.len() > 16 || !name.is_ascii() {
            return Err(invalid("unsupported Davis storage area").into());
        }
        lines.push(format!("SA     8{empty:56}{name:<16}", empty = ""));
        lines.push(format!("       0       0       0{count:>8}       T"));
    }
    Ok(lines)
}

fn pump_records(file: &Hdf5File, geometry: &str, nodes: &Table) -> R<Vec<String>> {
    let station = Table::read(file, "/Geometry/Pump Stations/Attributes")?;
    let pipes = Table::read(file, "/Geometry/Pipe Nodes/Attributes")?;
    let name = station.field(0, "Name")?;
    let inlet = station.field(0, "Inlet Pipe Node")?;
    let outlet = station.field(0, "Outlet SA/2D")?;
    let authored_name = value(geometry, "Pump Station")?
        .split(',')
        .next()
        .unwrap_or_default()
        .trim();
    if station.len() != 1 || name != authored_name {
        return Err(invalid("expected the single compiled Davis pump station").into());
    }

    let mut inlet_id = None;
    for row in 0..pipes.len() {
        let node = pipes.field(row, "Name")?;
        let system = pipes.field(row, "System Name")?;
        if format!("{system} [{node}]") == inlet && inlet_id.replace(row).is_some() {
            return Err(invalid("ambiguous Davis pump inlet").into());
        }
    }
    let inlet_id = inlet_id.ok_or_else(|| invalid("missing Davis pump inlet"))?;
    let inlet_record = inlet_id + 1;
    let mut outlet_id = None;
    for row in 0..nodes.len() {
        if nodes.field(row, "Name")? == outlet
            && nodes.field(row, "Type")? == "2D Area"
            && outlet_id.replace(row + 1).is_some()
        {
            return Err(invalid("ambiguous Davis pump outlet").into());
        }
    }
    let outlet_id = outlet_id.ok_or_else(|| invalid("missing Davis pump outlet"))?;

    let group: Vec<_> = value(geometry, "Pump Station Group")?
        .split(',')
        .map(str::trim)
        .collect();
    let [group_name, "False", startup, "", _] = group.as_slice() else {
        return Err(invalid("unsupported Davis pump group settings").into());
    };
    let startup = numeric(startup)?;
    let pump: Vec<_> = value(geometry, "Pump Station Group Pump")?
        .split(',')
        .map(str::trim)
        .collect();
    let [pump_name, on, off] = pump.as_slice() else {
        return Err(invalid("unsupported Davis pump start/stop settings").into());
    };
    let (on, off) = (numeric(on)?, numeric(off)?);
    let (_, hq) = geometry
        .split_once("\nPump Station Group HQ=")
        .ok_or_else(|| invalid("missing Davis pump ratings"))?;
    let mut hq = hq.lines();
    let count = hq
        .next()
        .ok_or_else(|| invalid("missing Davis pump rating count"))?
        .trim()
        .parse::<usize>()?;
    let fields: Vec<_> = hq
        .take_while(|line| !line.trim().is_empty())
        .flat_map(str::split_whitespace)
        .map(numeric)
        .collect::<R<_>>()?;
    let (pairs, remainder) = fields.as_chunks::<2>();
    if !remainder.is_empty() || pairs.len() != count {
        return Err(invalid("invalid Davis pump rating count").into());
    }
    // The native outlet/reference fields for this inlet type repeat the
    // one-based pipe inlet id. Unbound reference fields use -1.
    let mut lines = vec![
        format!("Pump  12{empty:56}{name:<16}", empty = ""),
        format!(
            "       1{inlet_record:>8}{outlet_id:>8}{inlet_record:>8}{empty:24}       F    .001 3.1E+38       F{inlet_id:>8}      -1      -1",
            empty = ""
        ),
        "Section - Pump Group Data".to_owned(),
        format!("{group_name:<16}       1{count:>8}       F       F{startup:>8}        "),
    ];
    for row in pairs.chunks(5) {
        // Source is head/discharge. The execution sidecar stores discharge/head.
        let packed = row
            .iter()
            .map(|[head, discharge]| format!("{discharge:>8}{head:>8}"))
            .collect::<String>();
        lines.push(packed);
    }
    lines.push(format!("{pump_name:<16}{on:>8}{off:>8}"));
    Ok(lines)
}

fn execution(
    file: &Hdf5File,
    plan: &str,
    geometry: &str,
    nodes: &Table,
    first: usize,
    areas: Vec<String>,
    include_pump: bool,
) -> R<Vec<u8>> {
    let area_count = areas.len() / 2;
    let total_nodes = nodes.len();
    let pump_count = usize::from(include_pump);
    let last = first + 1;
    let short = value(plan, "Short Identifier")?;
    let river = nodes.field(first - 1, "River")?;
    let lengths = file
        .dataset(&format!("{PREPROCESS}/XSEC Properties/SLGCH"))?
        .read_array::<f32>()?;
    if lengths.len() != 2 {
        return Err(invalid("expected two synthetic Davis cross sections").into());
    }
    let mut lines = [
        RELEASE,
        "Section - Arrays Sizes",
        &format!("{short:<64}"),
        "       1       1       0       2       8       F",
        &format!("{total_nodes:>8}{total_nodes:>8}       0       0       0       0       0       0"),
        &format!("       0       0       0       F       T       0       0       0{area_count:>8}       0       0       0"),
        &format!("       0       0       F       F       0{pump_count:>8}       0       F       0       0       F"),
        "       0",
        &format!("       1       1       0       F       T       F       0{total_nodes:>8}      30       T       T       F       0"),
        "       0     .01       F     .01      20      .3     .01       T       5       T       F",
        "Section - Expansion and Contraction Coefficients",
        &format!("       0       0{:>8}", first),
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
        &format!("       T       T{first:>8}{last:>8}        {river:<16}       F       F"),
        "Section - Encroachment Data",
        "Section - Observed Water Surface Data",
        "Section - Roughness Change Factors",
        "Section - Breach Data",
        "Section - Storage Area Data",
    ].map(str::to_owned).to_vec();
    lines.extend(areas);
    lines.push("Section - Storage Area Connection Data".to_owned());
    lines.push("Section - Pump Station Data".to_owned());
    if include_pump {
        lines.extend(pump_records(file, geometry, nodes)?);
    }
    lines.push("Section - River Reach Data".to_owned());
    for (offset, length) in lengths.iter().enumerate() {
        let reach = nodes.field(first + offset - 1, "Reach")?;
        let station = nodes.field(first + offset - 1, "Station")?;
        let length = if *length == 0.0 {
            String::new()
        } else {
            length.to_string()
        };
        // Synthetic cross sections share the same default section template
        // (four points, Manning n and tabulation settings) as Ether Hollow.
        lines.push(format!(
            "NODE   1{reach:<16}{station:<16}{length:>8}{empty:8}       0{empty:48}",
            empty = ""
        ));
        lines.extend([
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
        ].map(str::to_owned));
    }
    Ok(serialize(lines))
}

pub(crate) enum Profile {
    Davis,
    #[cfg(feature = "dss")]
    Klawitter {
        dss_hydrographs: usize,
    },
}

pub(crate) fn compile_synthetic_reach(
    project_path: &Path,
    plan_path: &Path,
    geometry_path: &Path,
    geometry_hdf: &Path,
    profile: Profile,
) -> R<Sidecars> {
    // Klawitter's plotting selections contain a Windows-1252 separator. The
    // title used by the legacy format is ASCII in both pinned projects.
    let project = fs::read(project_path)?;
    let title = project
        .split(|byte| *byte == b'\n')
        .find_map(|line| line.strip_prefix(b"Proj Title="))
        .ok_or_else(|| invalid("missing project title"))?;
    if !title.is_ascii() {
        return Err(invalid("expected an ASCII project title").into());
    }
    let title = std::str::from_utf8(title)?.trim();
    let plan = fs::read_to_string(plan_path)?;
    let geometry = fs::read_to_string(geometry_path)?;
    let file = Hdf5File::open(geometry_hdf)?;
    let nodes = Table::read(&file, &format!("{PREPROCESS}/Node Info/Node Attributes"))?;
    let project_name = project_path
        .file_stem()
        .and_then(|name| name.to_str())
        .ok_or_else(|| invalid("invalid project basename"))?;
    let mut reaches = Vec::new();
    for index in 0..nodes.len() {
        if nodes.field(index, "Type")? == "Cross Section" {
            reaches.push(index + 1);
        }
    }
    let [first, second] = reaches.as_slice() else {
        return Err(invalid("expected two synthetic reach nodes").into());
    };
    if second != &(first + 1) || *first < 2 {
        return Err(invalid("expected contiguous synthetic reach nodes").into());
    }
    let areas = area_records(&geometry)?;
    let area_count = areas.len() / 2;
    let (include_pump, hydrograph_count) = match profile {
        Profile::Davis => (true, 2),
        // Native Klawitter counts the area hydrographs alongside the synthetic
        // upstream inflow. The area payloads remain exclusively in the HDF.
        #[cfg(feature = "dss")]
        Profile::Klawitter { dss_hydrographs } => (false, dss_hydrographs + 1),
    };
    Ok(Sidecars {
        boundary: boundary(
            title,
            project_name,
            &plan,
            &nodes,
            *first,
            area_count,
            hydrograph_count,
        )?,
        execution: execution(&file, &plan, &geometry, &nodes, *first, areas, include_pump)?,
    })
}

pub fn compile(sources: &ProjectSources) -> R<Sidecars> {
    davis_hdf::require_profile(sources, &sources.manifest()?)?;
    compile_synthetic_reach(
        &sources.project,
        &sources.plan,
        &sources.geometry,
        &sources.geometry_hdf,
        Profile::Davis,
    )
}
