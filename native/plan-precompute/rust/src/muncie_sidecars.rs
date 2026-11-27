//! Sidecar records for the guarded 7.0.1 Muncie p03/g02 and p04/g04 profiles.
//!
//! The caller verifies the entire source revision. The positional flags and
//! unused record fields come from the native 7.0.1 profile. The hydraulic
//! inputs, section profiles, section coordinates, and lateral bindings come
//! from the authored files and the existing compiled geometry.

use crate::{
    R, event_date,
    geometry_source::{compound, trim_field},
    invalid, parse_dates, read_series,
    sidecar::Sidecars,
    source::ProjectSources,
    value,
};
use hdf5_reader::{ByteOrder, Datatype, Hdf5File};
use std::{collections::HashMap, fmt::Write, fs};

const RELEASE: &str = "HEC-RAS 7.0.1 June 2026";
const XS: &str = "/Geometry/Cross Sections";
const STRUCTURES: &str = "/Geometry/Structures";

fn fields(text: &str) -> Vec<&str> {
    text.split(',').map(str::trim).collect()
}

fn numeric(text: &str) -> &str {
    if text.starts_with("0.") {
        return &text[1..];
    }
    text
}

fn decimal(number: f64, places: usize) -> String {
    let padded = format!("{number:.places$}");
    let trimmed = padded.trim_end_matches('0').trim_end_matches('.');
    if trimmed == "-0" || trimmed.is_empty() {
        return "0".into();
    }
    numeric(trimmed).to_owned()
}

fn columns(output: &mut String, items: &[&str]) -> R<()> {
    for item in items {
        if item.len() > 8 {
            return Err(invalid("Muncie positional field exceeds eight bytes").into());
        }
        write!(output, "{item:>8}")?;
    }
    output.push('\n');
    Ok(())
}

fn output_pairs(output: &mut String, pairs: &[(String, String)]) -> R<()> {
    for row in pairs.chunks(5) {
        for (index, station) in row {
            write!(output, "{index:>8}{station:>8}")?;
        }
        output.push('\n');
    }
    Ok(())
}

struct Node<'a> {
    kind: &'a str,
    station: &'a str,
    lengths: [&'a str; 3],
    body: &'a str,
}

fn nodes(geometry: &str) -> R<Vec<Node<'_>>> {
    geometry
        .split("\nType RM Length L Ch R =")
        .skip(1)
        .map(|section| {
            let (header, body) = section
                .split_once('\n')
                .ok_or_else(|| invalid("missing node data"))?;
            let f = fields(header);
            let &[kind, station, left, center, right] = f.as_slice() else {
                return Err(invalid("unexpected Muncie node header fields").into());
            };
            Ok(Node {
                kind,
                station,
                lengths: [left, center, right],
                body,
            })
        })
        .collect()
}

fn after<'a>(text: &'a str, name: &str) -> R<impl Iterator<Item = &'a str>> {
    let mut lines = text.lines();
    if !lines.any(|line| line.starts_with(name)) {
        return Err(invalid(&format!("missing records after {name}")).into());
    }
    Ok(lines)
}

fn boundary(
    project: &str,
    plan: &str,
    flow: &str,
    node_ids: &HashMap<&str, usize>,
    river: &str,
    reach: &str,
) -> R<String> {
    let title = value(project, "Proj Title")?;
    let plan_title = value(plan, "Plan Title")?;
    let short = value(plan, "Short Identifier")?;
    let timing = value(plan, "Computation Interval")?;
    let instantaneous = value(plan, "Instantaneous Interval")?;
    let interval = value(plan, "Output Interval")?;
    let (start, end) = parse_dates(plan)?;
    let start_text = event_date(start);
    let end_text = event_date(end);
    let initial = fields(value(flow, "Initial Flow Loc")?);
    let &[initial_river, initial_reach, initial_rs, initial_flow] = initial.as_slice() else {
        return Err(invalid("invalid Muncie initial flow").into());
    };
    let slope_full = value(flow, "Friction Slope")?;
    let (slope, _) = slope_full
        .split_once(',')
        .ok_or_else(|| invalid("invalid Muncie friction slope"))?;
    let slope = numeric(slope);
    let initial_node = node_ids
        .get(initial_rs)
        .ok_or_else(|| invalid("initial flow station did not resolve"))?;
    if initial_river != river || initial_reach != reach || value(flow, "Interval")? != "1HOUR" {
        return Err(invalid("unexpected Muncie upstream initial flow or interval").into());
    }
    let mut text = format!(
        "{RELEASE}\n       1       1       0       0\n       0       0\n       F\n       1\n\
         Initial Conditions Flow Information\n       1        Initial Profile\n"
    );
    columns(&mut text, &[initial_flow, &initial_node.to_string()])?;
    writeln!(
        text,
        "Flow and Seasonal Roughness Flag (plan)\n       F       F\n       2       0       0\n\
         {three:>8}{zero:>8}{slope:>8}\n 3.1E+38\n       1       1       0       0\n       0       0\n       F\n\
         Project Title, Plan Title and Plan ShortID\n{title}\n{plan_title}\n{short:<64}\n\
         Job Control Information",
        three = 3,
        zero = 0,
    )?;
    for (key, val) in [
        ("Computation Interval ", timing),
        ("Warmup Interval      ", " 0 "),
        ("Instantaneous Profile", instantaneous),
        ("Hydrograph Interval  ", interval),
    ] {
        writeln!(text, "  {key} = {val}")?;
    }
    for (label, source) in [
        ("Theta Simulation     ", "UNET Theta"),
        ("Theta Warmup         ", "UNET Theta Warmup"),
        ("Friction Slope Method", "Unsteady Friction Slope Method"),
        ("Maximum Iterations   ", "UNET MxIter"),
        ("Max Iter WOImprovement", "UNET Max Iter WO Improvement"),
        ("Number Warmup Steps  ", "UNET MaxInSteps"),
        ("Abort DZ Tolerance   ", "UNET DZMax Abort"),
        ("DZ Tolerance         ", "UNET ZTol"),
        ("DZSA Tolerance       ", "UNET ZSATol"),
        ("DQ Tolerance         ", ""),
        ("Weir Flow Stability  ", "UNET WFStab"),
        ("Spillway Stability   ", "UNET SFStab"),
    ] {
        let v = if source.is_empty() {
            "3.1E+38"
        } else {
            numeric(value(plan, source)?)
        };
        let spacer = if source == "UNET Max Iter WO Improvement" {
            ""
        } else {
            " "
        };
        writeln!(text, "  {label}{spacer}= {v:>8}")?;
    }
    text.push_str(concat!(
        "  Write Restart File    =        F       F\n",
        "  Echo Input TS         =        F\n",
        "  Echo Parameters       =        F\n",
        "  Echo Output TS        =        F\n",
    ));
    writeln!(
        text,
        "  DSS Message Level     = {:>8}",
        value(plan, "UNET DSS MLevel")?
    )?;
    text.push_str(concat!(
        "  Write HDF5 File       =        T\n",
        "  Write DSS File        =        T\n",
        "Muncie.dss\n",
        "Computational Time Window\n",
    ));
    writeln!(
        text,
        "  Start Date/Time       = {start_text}\n  End Date/Time         = {end_text}"
    )?;
    text.push_str(concat!(
        "Initial Conditions (use restart file?)\n       F\n",
        "Log File Information\n       T-3.4E+38 3.4E+38\n",
        "Computation Level Output\n",
    ));
    writeln!(
        text,
        "       F-3.4E+38 3.4E+38       F       F       F       F       F       F       F       F       F{interval:>8}"
    )?;
    writeln!(
        text,
        "Mixed Flow - Acceleration term reduction based on Froude number"
    )?;
    columns(
        &mut text,
        &[
            "F",
            value(plan, "UNET Froude Power")?,
            value(plan, "UNET Froude Limit")?,
            "1",
        ],
    )?;
    text.push_str("Number of Gate Groups and Internal Boundaries with Gates\n       0       0       0       0\n");
    write_breach(&mut text, plan, node_ids, river, reach)?;
    text.push_str(
        "Hydrograph Data\n       1\n       F       F       T       F       F               F\n",
    );
    writeln!(
        text,
        "Upstream Flow Hydrograph - River: {river}  Reach: {reach}  RS: {initial_rs}"
    )?;
    let n = usize::try_from((end - start).num_hours())? + 1;
    let inflow = read_series(flow, "Flow Hydrograph")?;
    let series = inflow
        .get(..n)
        .ok_or_else(|| invalid("incomplete Muncie inflow time window"))?;
    writeln!(text, "{n:>8}")?;
    let pairs: Vec<_> = series
        .iter()
        .enumerate()
        .map(|(hour, v)| (hour.to_string(), decimal(f64::from(*v), 2)))
        .collect();
    output_pairs(&mut text, &pairs)?;
    text.push_str(" 3.4E+38\n       F       F       F       T       F\nDownstream Normal Depth\n");
    writeln!(text, "{slope:>8}")?;
    text.push_str(concat!(
        "Internal Observed Stage/Flow Boundaries\n       0\n",
        "Ground Water Interflows\n       0\n",
        "Old River Diversions\n       F\n",
        "Lateral Inflows, Ungaged Lateral Inflows, Outlet TS, and Observed DSS\n       0       0       0       0\n",
        "Stage and Flow Boundary and Ungaged Areas\n       0       0\n",
        "Time Slicing Parameters\n       F\n",
        "HYDROGRAPH LOCATIONS\n",
    ));
    let requested: Vec<_> = plan
        .lines()
        .filter_map(|line| line.strip_prefix("Stage Flow Hydrograph="))
        .map(|line| {
            let f = fields(line);
            let &[r, re, station] = f.as_slice() else {
                return Err(invalid("malformed Muncie hydrograph request").into());
            };
            if (r, re) != (river, reach) {
                return Err(invalid("hydrograph request outside Muncie reach").into());
            }
            node_ids
                .get(station)
                .copied()
                .ok_or_else(|| invalid("unknown hydrograph node").into())
        })
        .collect::<R<_>>()?;
    let upstream = *node_ids
        .get(initial_rs)
        .ok_or_else(|| invalid("missing upstream node"))?;
    let downstream = *node_ids
        .values()
        .max()
        .ok_or_else(|| invalid("missing downstream node"))?;
    let requested = if requested.is_empty() {
        vec![upstream, downstream]
    } else {
        requested
    };
    writeln!(text, " {} ", requested.len())?;
    for row in requested.chunks(10) {
        let ids: Vec<String> = row.iter().map(usize::to_string).collect();
        columns(
            &mut text,
            &ids.iter().map(String::as_str).collect::<Vec<_>>(),
        )?;
    }
    text.push_str("Rules (number of rule sets, number of lookbacks, number of tables)\n       0       0       0\nExtra Commands\n       0\n");
    Ok(text)
}

fn write_breach(
    text: &mut String,
    plan: &str,
    node_ids: &HashMap<&str, usize>,
    river: &str,
    reach: &str,
) -> R<()> {
    let active = plan
        .split("\nBreach Loc=")
        .filter_map(|block| {
            let (header, body) = block.split_once('\n')?;
            let f = fields(header);
            if let [r, re, station, "True", ""] = f.as_slice()
                && (*r, *re) == (river, reach)
            {
                Some((*station, body))
            } else {
                None
            }
        })
        .collect::<Vec<_>>();
    let &[(station, body)] = active.as_slice() else {
        return Err(invalid("expected one enabled Muncie breach").into());
    };
    let node_id = node_ids
        .get(station)
        .ok_or_else(|| invalid("breach node did not resolve"))?;
    let g = fields(value(body, "Breach Geom")?);
    let &[
        center,
        bottom_width,
        bottom_elevation,
        left,
        right,
        "True",
        piping,
        pipe_elevation,
        hours,
        weir,
    ] = g.as_slice()
    else {
        return Err(invalid("unexpected Muncie breach geometry").into());
    };
    let trigger_setting = fields(value(body, "Breach Start")?);
    let &["True", trigger, "", "", "False", "", "", "0"] = trigger_setting.as_slice() else {
        return Err(invalid("unexpected Muncie breach activation").into());
    };
    text.push_str("Breach Data\n       1\n");
    columns(
        text,
        &[
            &node_id.to_string(),
            center,
            numeric(piping),
            "T",
            "F",
            "",
            "",
            "",
            weir,
            "0",
            "T",
            "T",
            "",
            "0",
        ],
    )?;
    columns(
        text,
        &[
            bottom_width,
            bottom_elevation,
            "",
            numeric(left),
            numeric(right),
            "T",
            "F",
            "1",
        ],
    )?;
    columns(
        text,
        &[
            trigger,
            "0.",
            hours,
            pipe_elevation,
            "T",
            "F",
            "F",
            "",
            "",
            "F",
            "F",
        ],
    )?;
    let count: usize = value(body, "Breach Progression")?.parse()?;
    writeln!(text, "{count:>8}")?;
    for line in after(body, "Breach Progression=")?.take(count.div_ceil(5)) {
        writeln!(text, "{line}")?;
    }
    Ok(())
}

fn numeric_block<'a>(body: &'a str, label: &str, count: usize) -> R<Vec<&'a str>> {
    let items: Vec<_> = after(body, label)?.take(count).collect();
    if items.len() != count
        || items
            .iter()
            .any(|s| !s.is_ascii() || !s.len().is_multiple_of(8))
    {
        return Err(invalid("invalid fixed-width Muncie source block").into());
    }
    Ok(items)
}

fn write_cross_section(
    output: &mut String,
    node: &Node<'_>,
    reach: &str,
    [x, y]: [f64; 2],
) -> R<()> {
    let station = node.station;
    let [left, channel, right] = node.lengths;
    let coordinate = |value| {
        let mut text = decimal(value, 3);
        // The native fixed-decimal coordinate field keeps its decimal point
        // even when the thousandth-foot rounding gives an integer.
        if !text.contains('.') {
            text.push('.');
        }
        text
    };
    let x = coordinate(x);
    let y = coordinate(y);
    writeln!(
        output,
        "NODE   1{reach:<16}{station:<8}{left:>8}{channel:>8}{right:>8}       0{:16}{x:>16}{y:>16}",
        ""
    )?;
    output.push_str("       1       F\n");
    let body = node.body;
    let n: usize = value(body, "#Sta/Elev")?.parse()?;
    writeln!(output, "{n:>8}")?;
    for row in numeric_block(body, "#Sta/Elev=", n.div_ceil(5))? {
        writeln!(output, "{row}")?;
    }
    let manning = fields(value(body, "#Mann")?);
    if manning.as_slice() != ["3", "0", "0"] {
        return Err(invalid("unexpected Muncie Manning layout").into());
    }
    let lines = numeric_block(body, "#Mann=", 1)?;
    let roughness = lines[0].as_bytes();
    if roughness.len() != 72 {
        return Err(invalid("unexpected Muncie roughness record width").into());
    }
    let mut zones: Vec<(&str, &str)> = Vec::with_capacity(3);
    for triple in roughness.as_chunks::<24>().0 {
        let station = std::str::from_utf8(&triple[..8])?.trim();
        let n = std::str::from_utf8(&triple[8..16])?.trim();
        // At an authored duplicate breakpoint, the latter roughness owns
        // the downstream interval. The native execution file writes it once.
        if let Some(last) = zones.last_mut()
            && last.0 == station
        {
            last.1 = n;
        } else {
            zones.push((station, n));
        }
    }
    writeln!(output, "Section - XS Manning's/Roughness Data")?;
    columns(output, &[&zones.len().to_string(), "F", "F", "0"])?;
    for (station, n) in zones {
        write!(output, "{station:>8}{n:>8}")?;
    }
    output.push('\n');
    let banks = fields(value(body, "Bank Sta")?);
    let &[left, right] = banks.as_slice() else {
        return Err(invalid("unexpected Muncie bank station count").into());
    };
    let e = fields(value(body, "Exp/Cntr")?);
    let &[expansion, contraction] = e.as_slice() else {
        return Err(invalid("unexpected Muncie expansion and contraction coefficients").into());
    };
    columns(
        output,
        &[
            "",
            "",
            "",
            "",
            "F",
            "F",
            numeric(left),
            numeric(right),
            "F",
            "F",
            numeric(contraction),
            numeric(expansion),
            "",
            "",
        ],
    )?;
    output.push_str("       0       0       F\n");
    if body.lines().any(|line| line.starts_with("#XS Ineff=")) {
        let options = fields(value(body, "#XS Ineff")?);
        if options.as_slice() != ["1", "-1"] {
            return Err(invalid("unexpected Muncie ineffective area options").into());
        }
        let data = numeric_block(body, "#XS Ineff=", 1)?;
        let permanent = after(body, "Permanent Ineff=")?
            .next()
            .ok_or_else(|| invalid("missing Muncie ineffective area permanence field"))?;
        writeln!(output, "       1       F\n{}{permanent}", data[0])?;
    } else {
        output.push_str("       0       F\n");
    }
    let htab = fields(value(body, "XS HTab Starting El and Incr")?);
    let &[elevation, increment, count] = htab.as_slice() else {
        return Err(invalid("unexpected Muncie hydraulic table definition").into());
    };
    columns(output, &[elevation, numeric(increment), count])?;
    Ok(())
}

fn points(file: &Hdf5File, key: &str) -> R<Vec<[f64; 2]>> {
    let points = file.dataset(key)?.read_array::<f64>()?;
    if !matches!(points.shape(), [_, 2]) {
        return Err(invalid("expected Muncie XY coordinate pairs").into());
    }
    Ok((0..points.shape()[0])
        .map(|row| [points[[row, 0]], points[[row, 1]]])
        .collect())
}

fn intersect(xs: &[[f64; 2]], river: &[[f64; 2]]) -> R<[f64; 2]> {
    let subtract = |[a, b]: [f64; 2], [c, d]: [f64; 2]| [a - c, b - d];
    let cross = |[a, b]: [f64; 2], [c, d]: [f64; 2]| a * d - b * c;
    let mut intersections = Vec::new();
    for segment in xs.windows(2) {
        let u = subtract(segment[1], segment[0]);
        for track in river.windows(2) {
            let v = subtract(track[1], track[0]);
            let offset = subtract(track[0], segment[0]);
            let divisor = cross(u, v);
            if divisor == 0.0 {
                continue;
            }
            let s = cross(offset, v) / divisor;
            let t = cross(offset, u) / divisor;
            if (0.0..=1.0).contains(&s) && (0.0..=1.0).contains(&t) {
                intersections.push([segment[0][0] + s * u[0], segment[0][1] + s * u[1]]);
            }
        }
    }
    let &[point] = intersections.as_slice() else {
        return Err(
            invalid("expected one Muncie cutline intersection with the river centerline").into(),
        );
    };
    Ok(point)
}

struct WeirBinding {
    sid: usize,
    headwater: bool,
    target: String,
    station: String,
}

fn default_bindings(file: &Hdf5File) -> R<Vec<WeirBinding>> {
    let dataset = file.dataset(&format!("{STRUCTURES}/Default Weir Connectivity"))?;
    let (size, sid, id_width) = compound(&dataset, "SID")?;
    let (_, direction, direction_width) = compound(&dataset, "HW/TW")?;
    let (_, target, target_width) = compound(&dataset, "RS/FP")?;
    let Datatype::Compound { fields, .. } = dataset.dtype() else {
        return Err(invalid("expected compound Muncie weir connectivity").into());
    };
    let station_field = fields
        .iter()
        .find(|field| field.name == "Station")
        .ok_or_else(|| invalid("missing Muncie weir connectivity station"))?;
    let station = station_field.byte_offset as usize;
    if !matches!(
        station_field.datatype,
        Datatype::FloatingPoint {
            size: 4,
            byte_order: ByteOrder::LittleEndian
        }
    ) || station.checked_add(4).is_none_or(|end| end > size)
    {
        return Err(invalid("unexpected Muncie connectivity station field").into());
    }
    let raw = dataset.read_raw_bytes()?;
    if size == 0 || !raw.len().is_multiple_of(size) || id_width != 4 {
        return Err(invalid("unexpected Muncie weir connectivity record width").into());
    }
    raw.chunks_exact(size)
        .map(|row| {
            Ok(WeirBinding {
                sid: usize::try_from(i32::from_le_bytes(row[sid..sid + id_width].try_into()?))?,
                headwater: match trim_field(&row[direction..direction + direction_width])? {
                    "HW" => true,
                    "TW" => false,
                    _ => return Err(invalid("invalid Muncie weir connectivity direction").into()),
                },
                target: trim_field(&row[target..target + target_width])?.to_owned(),
                station: decimal(
                    f64::from(f32::from_le_bytes(row[station..station + 4].try_into()?)),
                    2,
                ),
            })
        })
        .collect()
}

fn write_weir(
    output: &mut String,
    node: &Node<'_>,
    reach: &str,
    sid: usize,
    bindings: &[WeirBinding],
    node_ids: &HashMap<&str, usize>,
    profile: &[(String, String)],
) -> R<()> {
    let station = node.station;
    let body = node.body;
    let count: usize = value(body, "Lateral Weir SE")?.parse()?;
    if count != profile.len() {
        return Err(invalid("Muncie lateral weir profile count differs").into());
    }
    let distance = value(body, "Lateral Weir Distance")?;
    let coefficient = value(body, "Lateral Weir Coef")?;
    let width = value(body, "Lateral Weir WD")?;
    let mut head = Vec::new();
    let mut tail = Vec::new();
    for row in bindings.iter().filter(|row| row.sid == sid) {
        if row.headwater {
            let target = node_ids
                .get(row.target.as_str())
                .ok_or_else(|| invalid("Muncie lateral headwater node did not resolve"))?;
            head.push((target.to_string(), row.station.clone()));
        } else {
            row.target.parse::<u32>()?;
            tail.push((row.target.clone(), row.station.clone()));
        }
    }
    writeln!(
        output,
        "NODE   6{reach:<16}{station:<8}{:24}       0{:16}",
        "", ""
    )?;
    output.push_str(
        "       F       2     .98       F                       F       F       T       F\n",
    );
    columns(
        output,
        &[
            "2",
            &count.to_string(),
            "T",
            coefficient,
            distance,
            "F",
            "0",
            "F",
            ".02",
            "F",
            "F",
            "F",
            "F",
            "",
            "",
            width,
            "",
            "F",
            "F",
            "0",
        ],
    )?;
    columns(
        output,
        &[
            "T",
            "1",
            "F",
            "0",
            "F",
            "F",
            "F",
            "0",
            "0",
            "T",
            &head.len().to_string(),
            &tail.len().to_string(),
            "F",
        ],
    )?;
    output_pairs(output, &head)?;
    output_pairs(output, &tail)?;
    output_pairs(output, profile)?;
    output.push_str(" 3.4E+38\nSection - Gate Data\n");
    Ok(())
}

fn execution(
    project: &str,
    plan: &str,
    geometry: &str,
    file: &Hdf5File,
    nodes: &[Node<'_>],
    ids: &HashMap<&str, usize>,
    (river, reach): (&str, &str),
) -> R<String> {
    let short = value(plan, "Short Identifier")?;
    let node_count = nodes.len() + 1;
    let info = file
        .dataset(&format!("{XS}/Polyline Info"))?
        .read_array::<i32>()?;
    let section_points = points(file, &format!("{XS}/Polyline Points"))?;
    let river_points = points(file, "/Geometry/River Centerlines/Polyline Points")?;
    let station_elev = file.dataset(&format!("{XS}/Station Elevation Values"))?;
    let manning = file.dataset(&format!("{XS}/Manning's n Values"))?;
    let row_count = match (manning.shape(), station_elev.shape()) {
        (&[mann, 2], &[n, 2]) => (mann, n),
        _ => return Err(invalid("Muncie geometry profile layout differs").into()),
    };
    let lateral = file
        .dataset(&format!("{STRUCTURES}/Profile Data"))?
        .read_array::<f32>()?;
    if !matches!(lateral.shape(), [_, 2]) {
        return Err(invalid("Muncie lateral profiles are not station/elevation pairs").into());
    }
    let lat_points: Vec<_> = (0..lateral.shape()[0])
        .map(|row| {
            (
                decimal(f64::from(lateral[[row, 0]]), 2),
                decimal(f64::from(lateral[[row, 1]]), 2),
            )
        })
        .collect();
    let weir_count = nodes.iter().filter(|node| node.kind == "6").count();
    let boundaries = nodes
        .first()
        .zip(nodes.last())
        .ok_or_else(|| invalid("missing Muncie nodes"))?;
    let first = ids[boundaries.0.station];
    let last = ids[boundaries.1.station];
    let area = fields(value(geometry, "Storage Area")?);
    let &[area_name, ..] = area.as_slice() else {
        return Err(invalid("missing Muncie storage area name").into());
    };
    let perimeter = value(geometry, "Storage Area Surface Line")?;
    let grid_area = file
        .dataset("/Geometry/GeomPreprocess/Storage Areas/NSAC")?
        .read_array::<i32>()?;
    if grid_area.shape() != [1] {
        return Err(invalid("unexpected Muncie storage area count").into());
    }
    let mut out = format!("{RELEASE}\nSection - Arrays Sizes\n{short:<64}\n");
    columns(
        &mut out,
        &[
            "1",
            "1",
            "0",
            &row_count.0.to_string(),
            &row_count.1.to_string(),
            "F",
        ],
    )?;
    columns(
        &mut out,
        &[
            &node_count.to_string(),
            &(node_count + weir_count).to_string(),
            "0",
            "0",
            "0",
            "0",
            &weir_count.to_string(),
            "0",
        ],
    )?;
    out.push_str(concat!(
        "       0       0       0       F       T       2       0       0       1       0       0       0\n",
        "       0       0       F       F       0       0       0       F       0       0       F\n",
        "       0\n",
    ));
    columns(
        &mut out,
        &[
            "1",
            "1",
            "0",
            "F",
            "T",
            "F",
            "0",
            &node_count.to_string(),
            value(plan, "Split Flow NTrial")?,
            "F",
            "F",
            "F",
            "0",
        ],
    )?;
    columns(
        &mut out,
        &[
            value(plan, "K Sum by GR")?,
            numeric(value(plan, "Std Step Tol")?),
            "F",
            numeric(value(plan, "Critical Tol")?),
            value(plan, "Num of Std Step Trials")?,
            numeric(value(plan, "Max Error Tol")?),
            numeric(value(plan, "UNET ZTol")?),
            "T",
            "5",
            "T",
            "F",
        ],
    )?;
    out.push_str("Section - Expansion and Contraction Coefficients\n");
    let global = fields(value(project, "Default Exp/Contr")?);
    let &[expansion, contraction] = global.as_slice() else {
        return Err(invalid("invalid Muncie global expansion/contraction").into());
    };
    columns(
        &mut out,
        &[
            numeric(contraction),
            numeric(expansion),
            value(plan, "Unsteady Friction Slope Method")?,
        ],
    )?;
    out.push_str(concat!(
        "Section - Job Control\n       1       3       1       F       F       1\n",
        "Section - Junction Information\n",
        "Section - Reach Boundaries\n",
    ));
    writeln!(
        out,
        "       T       T{first:>8}{last:>8}{:8}{river:<16}       F       F",
        ""
    )?;
    out.push_str(concat!(
        "Section - Encroachment Data\n",
        "Section - Observed Water Surface Data\n",
        "Section - Roughness Change Factors\n",
        "Section - Breach Data\n",
        "Section - Storage Area Data\n",
    ));
    writeln!(out, "SA     8{:56}{area_name}", "")?;
    columns(
        &mut out,
        &["", "", &grid_area[[0]].to_string(), perimeter, "T"],
    )?;
    out.push_str(concat!(
        "Section - Storage Area Connection Data\n",
        "Section - Pump Station Data\n",
        "Section - River Reach Data\n",
    ));
    let mut xs = 0;
    let mut structure = 0;
    let mut offset = 0;
    let bindings = default_bindings(file)?;
    for node in nodes {
        match node.kind {
            "1" => {
                if !matches!(info.shape(), [rows, 4] if xs < *rows) {
                    return Err(invalid("invalid Muncie cross-section polyline index").into());
                }
                let first = usize::try_from(info[[xs, 0]])?;
                let count = usize::try_from(info[[xs, 1]])?;
                let points = section_points.get(first..first + count).ok_or_else(|| {
                    invalid("Muncie cross-section coordinate range exceeds input")
                })?;
                write_cross_section(&mut out, node, reach, intersect(points, &river_points)?)?;
                xs += 1;
            }
            "6" => {
                let count: usize = value(node.body, "Lateral Weir SE")?.parse()?;
                let profile = lat_points
                    .get(offset..offset + count)
                    .ok_or_else(|| invalid("Muncie lateral profile range exceeds input"))?;
                write_weir(&mut out, node, reach, structure, &bindings, ids, profile)?;
                offset += count;
                structure += 1;
            }
            _ => return Err(invalid("unexpected Muncie node type").into()),
        }
    }
    if xs != info.shape()[0] || offset != lat_points.len() {
        return Err(invalid("Muncie geometry record counts differ").into());
    }
    Ok(out)
}

pub(crate) fn compile(sources: &ProjectSources) -> R<Sidecars> {
    let project = fs::read_to_string(&sources.project)?;
    let plan = fs::read_to_string(&sources.plan)?;
    let geometry = fs::read_to_string(&sources.geometry)?;
    let flow = fs::read_to_string(&sources.unsteady)?;
    let reach_id = fields(value(&geometry, "River Reach")?);
    let &[river, reach] = reach_id.as_slice() else {
        return Err(invalid("unexpected Muncie river and reach record").into());
    };
    let nodes = nodes(&geometry)?;
    let node_ids: HashMap<_, _> = nodes
        .iter()
        .enumerate()
        .map(|(index, node)| (node.station, index + 2))
        .collect();
    if node_ids.len() != nodes.len() {
        return Err(invalid("duplicate Muncie solver node station").into());
    }
    let file = Hdf5File::open(&sources.geometry_hdf)?;
    let boundary = boundary(&project, &plan, &flow, &node_ids, river, reach)?;
    let execution = execution(
        &project,
        &plan,
        &geometry,
        &file,
        &nodes,
        &node_ids,
        (river, reach),
    )?;
    Ok(Sidecars {
        boundary: boundary.replace('\n', "\r\n").into_bytes(),
        execution: execution.replace('\n', "\r\n").into_bytes(),
    })
}
