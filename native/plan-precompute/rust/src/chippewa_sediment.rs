//! 7.0.1 sediment HDF projection for the stock US-customary Chippewa p02.
//!
//! The captured profile retains fixed storage types, dataset labels and
//! defaults for source option fields outside the typed decoder. All dataset
//! records are derived from the XML or its observed solver sentinel rules.

use crate::{Encoder, R, from_hex, group, invalid, source::ProjectSources};
use ras_plan_sediment::{GRAIN_CLASSES, LoadKind, SedimentInput, decode_sediment};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::{collections::BTreeMap, fs, path::Path};

const BASE: &str = "/Sediment";
const BED: &str = "/Sediment/Bed Gradation Data";
const SOIL: &str = "/Sediment/Bed Gradation Data/TwoD Soil Grad";
const GRAIN: &str = "/Sediment/Grain Class Data";
const BOUNDARY: &str = "/Sediment/Boundary Conditions";
const OPTIONS: &str = "/Sediment/Options";
const EVENT: &str = "/Event Conditions/Sediment";
const AREA: &str = "Perimeter 1";
const NAN: f32 = f32::from_bits(0xffc0_0000);

type Payloads = BTreeMap<String, Vec<u8>>;
type Overrides = BTreeMap<(String, String), Vec<u8>>;

fn floats(values: impl IntoIterator<Item = f32>) -> Vec<u8> {
    values.into_iter().flat_map(f32::to_le_bytes).collect()
}

fn ints(values: impl IntoIterator<Item = i32>) -> Vec<u8> {
    values.into_iter().flat_map(i32::to_le_bytes).collect()
}

fn strings(values: impl IntoIterator<Item = impl AsRef<str>>, width: usize) -> R<Vec<u8>> {
    let mut bytes = Vec::new();
    for value in values {
        let value = value.as_ref();
        if !value.is_ascii() {
            return Err(invalid("sediment label is not ASCII").into());
        }
        let prefix = &value.as_bytes()[..width.min(value.len())];
        bytes.extend_from_slice(prefix);
        bytes.resize(bytes.len() + width - prefix.len(), 0);
    }
    Ok(bytes)
}

fn may_float(value: Option<f64>) -> f32 {
    value.map_or(NAN, |number| number as f32)
}

fn grain_data(input: &SedimentInput, data: &mut Payloads) -> R<()> {
    let classes = &input.grain_classes;
    let names = strings(classes.iter().map(|grain| &grain.name), 4)?;
    data.insert(format!("{GRAIN}/Grain Class Names"), names.clone());
    data.insert(format!("{EVENT}/Grain Class Names"), names);
    data.insert(
        format!("{GRAIN}/Cohesive Classes"),
        ints(classes.iter().map(|grain| i32::from(grain.cohesive))),
    );
    data.insert(
        format!("{GRAIN}/Density Data"),
        floats(classes.iter().flat_map(|grain| {
            [
                may_float(grain.specific_gravity),
                may_float(grain.porosity),
                may_float(grain.unit_weight),
            ]
        })),
    );
    data.insert(
        format!("{GRAIN}/Grain Class Bounds"),
        floats(classes.iter().flat_map(|grain| {
            [
                grain.lower as f32,
                grain.midpoint as f32,
                grain.upper as f32,
            ]
        })),
    );
    data.insert(
        format!("{GRAIN}/Settling Depth"),
        floats(classes.iter().map(|grain| may_float(grain.settling_depth))),
    );
    Ok(())
}

fn bed_data(input: &SedimentInput, data: &mut Payloads) -> R<()> {
    let gradations = &input.gradations;
    let groups = &input.bed_layer_groups;
    if gradations
        .iter()
        .any(|item| item.format != "Cumulative" || item.cohesive != "Global")
    {
        return Err(invalid("unsupported Chippewa gradation method").into());
    }
    data.insert(
        format!("{BED}/Names"),
        strings(
            std::iter::once("").chain(gradations.iter().map(|item| item.name.as_str())),
            100,
        )?,
    );
    let cohesive_default = [NAN, NAN, NAN, NAN, 0.0, NAN, NAN, 0.0];
    data.insert(
        format!("{BED}/Base Cohesive"),
        floats(std::iter::repeat_n(0.0, 8).chain(gradations.iter().flat_map(|_| cohesive_default))),
    );
    data.insert(
        format!("{BED}/Gradation Collection"),
        floats(
            std::iter::repeat_n(0.0, GRAIN_CLASSES).chain(
                gradations
                    .iter()
                    .flat_map(|item| item.values.map(may_float)),
            ),
        ),
    );
    data.insert(
        format!("{BED}/Layer Groups"),
        strings(
            std::iter::once("").chain(groups.iter().map(|item| item.name.as_str())),
            100,
        )?,
    );
    let mut offset = 1i32;
    let mut extents = vec![0, 0];
    let mut names = vec![String::new()];
    let mut thickness = vec![0.0];
    for entry in groups {
        let n = i32::try_from(entry.layers.len())?;
        extents.extend([offset, n]);
        offset += n;
        for layer in &entry.layers {
            names.push(format!("{},{}", entry.name, layer.gradation));
            thickness.push(layer.thickness as f32);
        }
    }
    data.insert(format!("{BED}/Layer Info"), ints(extents));
    data.insert(format!("{BED}/Layer Names"), strings(names, 100)?);
    data.insert(format!("{BED}/Thickness"), floats(thickness));
    data.insert(
        format!("{SOIL}/Soil Type Gradations"),
        strings(
            input
                .soils
                .iter()
                .map(|soil| &soil.gradation_or_layer_group),
            50,
        )?,
    );
    data.insert(
        format!("{SOIL}/Soil Type Names"),
        strings(input.soils.iter().map(|soil| &soil.soil), 50)?,
    );
    let ids = input
        .soils
        .iter()
        .map(|soil| i32::try_from(soil.id).map(|id| id - 1))
        .collect::<std::result::Result<Vec<_>, _>>()?;
    data.insert(format!("{SOIL}/Soil Type ID"), ints(ids));
    Ok(())
}

fn loads(input: &SedimentInput, data: &mut Payloads, overrides: &mut Overrides) -> R<()> {
    for condition in &input.loads {
        match condition.kind {
            LoadKind::Equilibrium => {
                let line = condition
                    .boundary_line
                    .as_deref()
                    .ok_or_else(|| invalid("expected named 2D equilibrium load"))?;
                data.insert(
                    format!("{BOUNDARY}/Equilibrium Load/SA: {AREA} BCLine: {line}"),
                    strings([AREA, line], 10)?,
                );
            }
            LoadKind::RatingCurve => {
                let (Some(river), Some(reach), Some(station), Some(curve)) = (
                    &condition.river,
                    &condition.reach,
                    &condition.river_station,
                    &condition.rating_curve,
                ) else {
                    return Err(invalid("missing dormant rating-curve location or data").into());
                };
                let origin = format!(
                    "{BOUNDARY}/Sediment Rating Curve/River: {river} Reach: {reach} RS: {station}"
                );
                let mut bytes = floats(curve.rows.iter().map(|row| may_float(row.flow)));
                bytes.extend(floats(curve.rows.iter().map(|row| may_float(row.load))));
                for grain in 0..GRAIN_CLASSES {
                    bytes.extend(floats(
                        curve.rows.iter().map(|row| may_float(row.gradation[grain])),
                    ));
                }
                data.insert(format!("{origin}/Flow Load"), bytes);
                let divert = i32::from(condition.diversion.unwrap_or(false));
                overrides.insert((origin.clone(), "Diversion Flag".into()), ints([divert]));
                overrides.insert(
                    (origin, "Load or Conc".into()),
                    ints([curve.load_or_concentration.unwrap_or(0)]),
                );
            }
            LoadKind::Unspecified => {}
            LoadKind::Other(_) => return Err(invalid("unsupported sediment load kind").into()),
        }
    }
    Ok(())
}

fn selected_options(input: &SedimentInput, overrides: &mut Overrides) {
    let settings = &input.options;
    let methods = &settings.two_d;
    let ad = format!("{OPTIONS}/AD Parameters");
    let m2d = format!("{OPTIONS}/2D Methods");
    let mix = format!("{OPTIONS}/Mixing Parameters");
    let floats_to_encode = [
        (
            format!("{ad}/Total"),
            "Adaptation Length",
            settings.adaptation_length,
        ),
        (ad.clone(), "Method", f64::from(settings.routing_method)),
        (ad, "Partition Method", f64::from(settings.partition_method)),
        (m2d.clone(), "Angle of Repose", methods.angle_of_repose),
        (
            m2d.clone(),
            "Morphological Acceleration",
            methods.morphological_acceleration,
        ),
        (
            m2d.clone(),
            "Relaxation Coefficient",
            methods.relaxation_factor,
        ),
        (
            m2d.clone(),
            "Slope Correction Factor",
            methods.slope_correction,
        ),
        (
            m2d.clone(),
            "TwoD Erodibility",
            f64::from(methods.erodibility_mode),
        ),
        (
            mix.clone(),
            "Active Multiplier",
            settings.active_layer_multiplier,
        ),
        (
            mix.clone(),
            "Capacity Partitioning Method",
            f64::from(settings.capacity_partition_method),
        ),
        (
            mix.clone(),
            "Capacity Percentage",
            settings.capacity_partition_inflow,
        ),
        (mix.clone(), "Hiding Beta", settings.hiding_beta),
        (
            mix.clone(),
            "Min Active Thickness",
            settings.active_layer_max_thickness,
        ),
    ];
    for (group_name, name, value) in floats_to_encode {
        overrides.insert((group_name, name.to_owned()), floats([value as f32]));
    }
    let integers = [
        (
            format!("{GRAIN}/Density Data"),
            "Density Method",
            settings.density_method,
        ),
        (
            m2d.clone(),
            "Capacity Only",
            i32::from(methods.capacity_only),
        ),
        (
            m2d.clone(),
            "Hindered Settling",
            i32::from(methods.hindered_settling),
        ),
        (
            m2d.clone(),
            "Maximum Av Iterations",
            methods.max_iterations as i32,
        ),
        (
            m2d.clone(),
            "Use Avalanching",
            i32::from(methods.avalanching),
        ),
        (
            m2d,
            "Use Capacity for Blank Grads",
            i32::from(methods.blank_equilibrium.unwrap_or(false)),
        ),
    ];
    for (group_name, name, value) in integers {
        overrides.insert((group_name, name.to_owned()), ints([value]));
    }
    let strings_to_encode = [
        (
            BASE.to_owned(),
            "Fall Velocity Method",
            &settings.fall_velocity_method,
        ),
        (BASE.to_owned(), "Sorting Method", &settings.sorting_method),
        (
            BASE.to_owned(),
            "Transport Function",
            &settings.transport_function,
        ),
        (
            mix.clone(),
            "Active Layer Method",
            &settings.active_layer_method,
        ),
        (
            mix.clone(),
            "Exchange Increment Method",
            &settings.exchange_increment_method,
        ),
        (mix, "Hiding Function", &settings.hiding_method),
    ];
    for (group_name, name, value) in strings_to_encode {
        overrides.insert((group_name, name.to_owned()), value.as_bytes().to_vec());
    }
}

fn field_text<'a>(item: &'a Value, key: &str) -> R<&'a str> {
    item[key].as_str().ok_or_else(|| invalid(key).into())
}

fn field_size(item: &Value) -> R<usize> {
    Ok(usize::try_from(
        item["size"].as_u64().ok_or_else(|| invalid("field size"))?,
    )?)
}

fn field_bytes(encoder: &mut Encoder<'_>, item: &Value, raw: &[u8]) -> R<Value> {
    let size = field_size(item)?;
    let shape: Option<Vec<usize>> = serde_json::from_value(item["shape"].clone())?;
    let elements = shape.as_ref().map_or(1, |dims| dims.iter().product());
    if raw.len() != size * elements {
        return Err(invalid(&format!("invalid raw length for {}", item["name"])).into());
    }
    encoder.data(
        field_text(item, "name")?,
        shape,
        field_text(item, "dtype_hex")?,
        size,
        raw,
    )
}

fn attributes(encoder: &mut Encoder<'_>, item: &Value, overrides: &mut Overrides) -> R<Vec<Value>> {
    let path = field_text(item, "name")?;
    item["attrs"]
        .as_array()
        .ok_or_else(|| invalid("profile attrs"))?
        .iter()
        .map(|attr| {
            let name = field_text(attr, "name")?;
            let raw = match overrides.remove(&(path.to_owned(), name.to_owned())) {
                Some(value) => value,
                None => from_hex(field_text(attr, "raw_hex")?)?,
            };
            field_bytes(encoder, attr, &raw)
        })
        .collect()
}

const SEDIMENT_PROFILE_SHA256: &str =
    "bf496f7b662b9e5953d1b481f56c5db64555e5b7063d651615a221aed055f575";

fn profile_digest(text: &str) -> R<String> {
    const PREFIX: &str = r#" MorphAcc=""#;
    let (before, value_and_tail) = text
        .split_once(PREFIX)
        .ok_or_else(|| invalid("missing Chippewa morphology acceleration factor"))?;
    let (value, after) = value_and_tail
        .split_once('"')
        .ok_or_else(|| invalid("unterminated Chippewa morphology acceleration factor"))?;
    // Keep the accepted variant bounded to the 1 and 2 factors under
    // qualification. Every other byte still participates in the stock pin.
    if !matches!(value, "1" | "2") || after.contains(PREFIX) {
        return Err(invalid("unsupported Chippewa morphology acceleration factor").into());
    }
    let mut digest = Sha256::new();
    digest.update(before.as_bytes());
    digest.update(PREFIX.as_bytes());
    digest.update(br#"1""#);
    digest.update(after.as_bytes());
    Ok(format!("{:x}", digest.finalize()))
}

pub(super) fn read_profile_source(path: &Path) -> R<String> {
    let text = fs::read_to_string(path)?;
    if profile_digest(&text)? != SEDIMENT_PROFILE_SHA256 {
        return Err(invalid("unsupported Chippewa sediment XML revision").into());
    }
    Ok(text)
}

pub fn append(encoder: &mut Encoder<'_>, schema: &mut Value, sources: &ProjectSources) -> R<()> {
    let path = sources
        .sediment
        .as_ref()
        .ok_or_else(|| invalid("missing sediment source"))?;
    if sources.plan_number != "02"
        || sources.geometry_number != "01"
        || !sources.english
        || !sources.sediment_active
        || sources.project.file_name().and_then(|name| name.to_str()) != Some("Chippewa_2D.prj")
    {
        return Err(invalid("requires the Chippewa p02 7.0.1 sediment profile").into());
    }
    let input = decode_sediment(&read_profile_source(path)?)?;
    let mut raw_datasets = Payloads::new();
    let mut overrides = Overrides::new();
    grain_data(&input, &mut raw_datasets)?;
    bed_data(&input, &mut raw_datasets)?;
    loads(&input, &mut raw_datasets, &mut overrides)?;
    selected_options(&input, &mut overrides);
    let undefined = f32::from_bits(0x7f7f_fffd);
    raw_datasets.insert(
        format!("{OPTIONS}/Cohesive Parameters/Flocculation/Hwang"),
        floats([undefined; 4].into_iter().chain([0.0; 8])),
    );
    raw_datasets.insert(
        format!("{OPTIONS}/Cohesive Parameters/Global Parameters"),
        floats([NAN; 6].into_iter().chain([0.0; 12])),
    );

    let profile: Value = serde_json::from_str(include_str!("chippewa_p02_sediment_schema.json"))?;
    let groups = schema["groups"]
        .as_array_mut()
        .ok_or_else(|| invalid("missing groups"))?;
    for item in profile["groups"]
        .as_array()
        .ok_or_else(|| invalid("invalid sediment groups"))?
    {
        groups.push(group(
            field_text(item, "name")?,
            attributes(encoder, item, &mut overrides)?,
        ));
    }
    let datasets = schema["datasets"]
        .as_array_mut()
        .ok_or_else(|| invalid("missing datasets"))?;
    for item in profile["datasets"]
        .as_array()
        .ok_or_else(|| invalid("invalid sediment datasets"))?
    {
        let name = field_text(item, "name")?;
        let raw = raw_datasets
            .remove(name)
            .ok_or_else(|| invalid(&format!("missing authored dataset {name}")))?;
        let mut record = field_bytes(encoder, item, &raw)?;
        for key in ["chunks", "max_shape", "deflate", "shuffle"] {
            record[key] = item[key].clone();
        }
        if let Some(hex) = item["fill_hex"].as_str() {
            let raw_fill = from_hex(hex)?;
            let file = encoder.data(
                name,
                None,
                field_text(item, "dtype_hex")?,
                field_size(item)?,
                &raw_fill,
            )?;
            record["fill"] = file["data"].clone();
        }
        record["attrs"] = json!(attributes(encoder, item, &mut overrides)?);
        datasets.push(record);
    }
    if !raw_datasets.is_empty() || !overrides.is_empty() {
        return Err(invalid("sediment projection emitted undeclared records").into());
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn only_the_supported_morphology_factor_is_normalized() {
        let stock = r#"<TwoD_Method MorphAcc="1" TwoDEr="1"/>"#;
        let variant = r#"<TwoD_Method MorphAcc="2" TwoDEr="1"/>"#;
        let unrelated_change = r#"<TwoD_Method MorphAcc="2" TwoDEr="2"/>"#;
        assert_eq!(
            profile_digest(stock).unwrap(),
            format!("{:x}", Sha256::digest(stock))
        );
        assert_eq!(
            profile_digest(stock).unwrap(),
            profile_digest(variant).unwrap()
        );
        assert_ne!(
            profile_digest(stock).unwrap(),
            profile_digest(unrelated_change).unwrap()
        );
        for invalid in [
            r#"<TwoD_Method MorphAcc="0"/>"#,
            r#"<TwoD_Method MorphAcc="3"/>"#,
            r#"<TwoD_Method MorphAcc="2.0"/>"#,
            r#"<TwoD_Method MorphAcc="2" MorphAcc="1"/>"#,
        ] {
            assert!(profile_digest(invalid).is_err(), "{invalid}");
        }
    }
}
