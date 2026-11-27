//! Decode authored HEC-RAS 2D sediment settings before solver projection.
//!
//! The XML carries physical numbers without identifying all their units.
//! Callers must retain the project unit system and coordinate provenance.
//! Missing values remain missing, and native solver defaults are applied in
//! a later stage after reference captures establish the required mappings.

use roxmltree::{Document, Node};
use std::{collections::BTreeMap, error::Error, fmt, str::FromStr};

pub const GRAIN_CLASSES: usize = 20;
pub type GrainValues = [Option<f64>; GRAIN_CLASSES];

#[derive(Debug, Clone, PartialEq)]
pub struct SedimentInput {
    pub file_version: u32,
    pub authoring_version: String,
    pub title: String,
    pub grain_classes: [GrainClass; GRAIN_CLASSES],
    pub gradations: Vec<Gradation>,
    pub bed_layer_groups: Vec<BedLayerGroup>,
    pub soils: Vec<SoilAssociation>,
    pub loads: Vec<SedimentLoad>,
    pub options: SedimentOptions,
}

#[derive(Debug, Clone, PartialEq)]
pub struct GrainClass {
    pub name: String,
    pub lower: f64,
    pub midpoint: f64,
    pub upper: f64,
    pub specific_gravity: Option<f64>,
    pub porosity: Option<f64>,
    pub unit_weight: Option<f64>,
    pub settling_depth: Option<f64>,
    pub cohesive: bool,
}

#[derive(Debug, Clone, PartialEq)]
pub struct Gradation {
    pub name: String,
    pub format: String,
    pub cohesive: String,
    pub values: GrainValues,
}

#[derive(Debug, Clone, PartialEq)]
pub struct BedLayerGroup {
    pub name: String,
    /// The authored text may encode HEC-RAS's undefined-value sentinel.
    pub deposit_thickness: Option<f64>,
    pub layers: Vec<BedLayer>,
}

#[derive(Debug, Clone, PartialEq)]
pub struct BedLayer {
    pub thickness: f64,
    pub gradation: String,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SoilAssociation {
    pub id: u32,
    pub soil: String,
    pub gradation_or_layer_group: String,
}

#[derive(Debug, Clone, PartialEq)]
pub struct SedimentLoad {
    pub river: Option<String>,
    pub reach: Option<String>,
    pub river_station: Option<String>,
    pub junction: Option<String>,
    pub boundary_line: Option<String>,
    pub kind: LoadKind,
    pub rating_curve: Option<RatingCurve>,
    pub diversion: Option<bool>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum LoadKind {
    Unspecified,
    Equilibrium,
    RatingCurve,
    Other(String),
}

#[derive(Debug, Clone, PartialEq)]
pub struct RatingCurve {
    pub load_or_concentration: Option<i32>,
    pub rows: Vec<RatingPoint>,
}

#[derive(Debug, Clone, PartialEq)]
pub struct RatingPoint {
    pub flow: Option<f64>,
    pub load: Option<f64>,
    pub gradation: GrainValues,
}

#[derive(Debug, Clone, PartialEq)]
pub struct SedimentOptions {
    pub transport_function: String,
    pub fall_velocity_method: String,
    pub bed_shear_method: String,
    pub density_method: i32,
    pub global_specific_gravity: f64,
    pub unit_weight_type: String,
    pub sand_unit_weight: f64,
    pub silt_unit_weight: f64,
    pub clay_unit_weight: f64,
    pub sorting_method: String,
    pub active_layer_method: String,
    pub active_layer_max_thickness: f64,
    pub active_layer_multiplier: f64,
    pub exchange_increment_method: String,
    pub hiding_method: String,
    pub hiding_beta: f64,
    pub capacity_partition_method: i32,
    pub capacity_partition_inflow: f64,
    pub routing_method: i32,
    pub partition_method: i32,
    pub adaptation_length: f64,
    pub two_d: TwoDOptions,
}

#[derive(Debug, Clone, PartialEq)]
pub struct TwoDOptions {
    pub erodibility_mode: i32,
    pub splash_method: i32,
    pub morphological_acceleration: f64,
    /// Encoded source value, including the native sentinel where authored.
    pub slope_correction: f64,
    pub hindered_settling: bool,
    pub blank_equilibrium: Option<bool>,
    pub capacity_only: bool,
    pub simulation_components: i32,
    pub avalanching: bool,
    pub angle_of_repose: f64,
    pub max_iterations: u32,
    pub relaxation_factor: f64,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SedimentPlan {
    pub run_sediment: bool,
    pub sediment_file: String,
    pub global_equation: Option<i32>,
    pub area_equations: BTreeMap<String, i32>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct DecodeError(String);

impl fmt::Display for DecodeError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(&self.0)
    }
}

impl Error for DecodeError {}

fn err(message: impl Into<String>) -> DecodeError {
    DecodeError(message.into())
}

fn child<'a, 'input>(node: Node<'a, 'input>, name: &str) -> Result<Node<'a, 'input>, DecodeError> {
    let mut matches = children(node, name);
    let result = matches
        .next()
        .ok_or_else(|| err(format!("missing {name} in {}", node.tag_name().name())))?;
    if matches.next().is_some() {
        return Err(err(format!(
            "duplicate {name} in {}",
            node.tag_name().name()
        )));
    }
    Ok(result)
}

fn children<'a, 'input>(
    node: Node<'a, 'input>,
    name: &str,
) -> impl Iterator<Item = Node<'a, 'input>> {
    let name = name.to_owned();
    node.children()
        .filter(move |node| node.has_tag_name(name.as_str()))
}

fn raw<'a, 'input>(node: Node<'a, 'input>, key: &str) -> Result<&'a str, DecodeError> {
    node.attribute(key)
        .ok_or_else(|| err(format!("missing {}@{key}", node.tag_name().name())))
}

fn label(node: Node<'_, '_>, key: &str) -> Result<String, DecodeError> {
    let value = raw(node, key)?.trim();
    if value.is_empty() {
        return Err(err(format!("empty {}@{key}", node.tag_name().name())));
    }
    Ok(value.to_owned())
}

fn parse<T: FromStr>(value: &str, context: &str) -> Result<T, DecodeError> {
    value
        .parse()
        .map_err(|_| err(format!("invalid {context}: {value:?}")))
}

fn number(value: &str, context: &str) -> Result<f64, DecodeError> {
    let result: f64 = parse(value, context)?;
    if !result.is_finite() {
        return Err(err(format!("nonfinite {context}: {value:?}")));
    }
    Ok(result)
}

fn context(node: Node<'_, '_>, key: &str) -> String {
    format!("{}@{key}", node.tag_name().name())
}

fn num(node: Node<'_, '_>, key: &str) -> Result<f64, DecodeError> {
    number(raw(node, key)?.trim(), &context(node, key))
}

fn int<T: FromStr>(node: Node<'_, '_>, key: &str) -> Result<T, DecodeError> {
    parse(raw(node, key)?.trim(), &context(node, key))
}

fn flag(value: &str, context: &str) -> Result<bool, DecodeError> {
    match value {
        "0" => Ok(false),
        "1" | "-1" => Ok(true),
        _ => Err(err(format!("invalid {context} flag: {value:?}"))),
    }
}

fn boolean(node: Node<'_, '_>, key: &str) -> Result<bool, DecodeError> {
    flag(raw(node, key)?.trim(), &context(node, key))
}

fn nonblank<'a, 'input>(node: Node<'a, 'input>, key: &str) -> Option<&'a str> {
    node.attribute(key)
        .map(str::trim)
        .filter(|value| !value.is_empty())
}

fn opt_num(node: Node<'_, '_>, key: &str) -> Result<Option<f64>, DecodeError> {
    nonblank(node, key)
        .map(|value| number(value, &context(node, key)))
        .transpose()
}

fn sparse_grains(node: Node<'_, '_>) -> Result<GrainValues, DecodeError> {
    let mut values = [None; GRAIN_CLASSES];
    for attr in node.attributes() {
        let Some(suffix) = attr.name().strip_prefix("GC") else {
            continue;
        };
        let index: usize = parse(suffix, "grain index")?;
        if index == 0 || index > values.len() {
            return Err(err(format!("grain index out of range: {index}")));
        }
        values[index - 1] = opt_num(node, attr.name())?;
    }
    Ok(values)
}

fn grains(node: Node<'_, '_>) -> Result<[GrainClass; GRAIN_CLASSES], DecodeError> {
    let mut parameters = BTreeMap::new();
    for p in children(node, "Grain_Class_Parameter") {
        let bound = raw(p, "Bound")?;
        if parameters.insert(bound, p).is_some() {
            return Err(err(format!("duplicate grain-class parameter {bound}")));
        }
    }
    let get = |key| {
        parameters
            .get(key)
            .copied()
            .ok_or_else(|| err(format!("missing grain-class parameter {key}")))
    };
    let mut result = Vec::with_capacity(GRAIN_CLASSES);
    for i in 1..=GRAIN_CLASSES {
        let gc = format!("GC{i}");
        let grain = GrainClass {
            name: label(get("Label")?, &format!("Label{i}"))?,
            lower: num(get("Lower")?, &gc)?,
            midpoint: num(get("Midpoint")?, &gc)?,
            upper: num(get("Upper")?, &gc)?,
            specific_gravity: opt_num(get("SpecificGravity")?, &format!("SG{i}"))?,
            porosity: opt_num(get("Porosity")?, &format!("Porosity{i}"))?,
            unit_weight: opt_num(get("Unit_Weight")?, &format!("UW{i}"))?,
            settling_depth: opt_num(get("SettleDepth")?, &format!("De{i}"))?,
            cohesive: boolean(get("Cohesive")?, &format!("KP{i}"))?,
        };
        if grain.lower < 0.0 || grain.lower > grain.midpoint || grain.midpoint > grain.upper {
            return Err(err(format!("invalid bounds for grain class {i}")));
        }
        result.push(grain);
    }
    result
        .try_into()
        .map_err(|_| err("unexpected grain-class count"))
}

fn gradations(node: Node<'_, '_>) -> Result<Vec<Gradation>, DecodeError> {
    children(node, "Sample")
        .map(|sample| {
            let values = sparse_grains(child(sample, "Gradation")?)?;
            let format = label(sample, "Format")?;
            let name = label(sample, "Name")?;
            if format == "Cumulative" {
                let mut previous = 0.0;
                for value in values.iter().flatten() {
                    if *value < previous || *value > 100.0 {
                        return Err(err(format!("invalid cumulative sample {name}")));
                    }
                    previous = *value;
                }
            }
            Ok(Gradation {
                name,
                format,
                cohesive: label(sample, "Cohesive")?,
                values,
            })
        })
        .collect()
}

fn layer_groups(node: Node<'_, '_>) -> Result<Vec<BedLayerGroup>, DecodeError> {
    children(node, "Layer_Group")
        .map(|group| {
            let count: usize = int(group, "NLayers")?;
            let thicknesses = child(group, "Layer_Thickness")?;
            let gradations = child(group, "Layer_Gradation")?;
            if count == 0
                || thicknesses.attributes().len() != count
                || gradations.attributes().len() != count
            {
                return Err(err("bed layer property count disagrees with NLayers"));
            }
            let mut layers = Vec::with_capacity(count);
            for i in 1..=count {
                let key = format!("Layer{i}");
                let thickness = num(thicknesses, &key)?;
                if thickness < 0.0 {
                    return Err(err(format!("negative thickness for {key}")));
                }
                layers.push(BedLayer {
                    thickness,
                    gradation: label(gradations, &key)?,
                });
            }
            Ok(BedLayerGroup {
                name: label(group, "Name")?,
                deposit_thickness: opt_num(group, "Deposit_Thickness")?,
                layers,
            })
        })
        .collect()
}

fn soil_associations(node: Node<'_, '_>) -> Result<Vec<SoilAssociation>, DecodeError> {
    children(node, "TwoDGradation")
        .map(|soil| {
            Ok(SoilAssociation {
                id: int(soil, "SoilID")?,
                soil: label(soil, "SoilType")?,
                gradation_or_layer_group: label(soil, "Gradation")?,
            })
        })
        .collect()
}

fn validate_soils(
    gradations: &[Gradation],
    layers: &[BedLayerGroup],
    soils: &[SoilAssociation],
) -> Result<(), DecodeError> {
    let mut targets = std::collections::BTreeSet::new();
    for name in gradations
        .iter()
        .map(|g| &g.name)
        .chain(layers.iter().map(|g| &g.name))
    {
        if !targets.insert(name.as_str()) {
            return Err(err(format!(
                "ambiguous bed gradation or layer group {name:?}"
            )));
        }
    }
    let samples: std::collections::BTreeSet<_> =
        gradations.iter().map(|g| g.name.as_str()).collect();
    for group in layers {
        for layer in &group.layers {
            if layer.gradation != "Non-erodible surface"
                && !samples.contains(layer.gradation.as_str())
            {
                return Err(err(format!(
                    "unknown layer gradation {:?}",
                    layer.gradation
                )));
            }
        }
    }
    let mut soil_ids = std::collections::BTreeSet::new();
    for soil in soils {
        if !soil_ids.insert(soil.id) {
            return Err(err(format!("duplicate soil ID {}", soil.id)));
        }
        if !targets.contains(soil.gradation_or_layer_group.as_str()) {
            return Err(err(format!(
                "unknown soil gradation {:?}",
                soil.gradation_or_layer_group
            )));
        }
    }
    Ok(())
}

fn rating_curve(node: Node<'_, '_>) -> Result<RatingCurve, DecodeError> {
    let load_or_concentration = nonblank(node, "LoadOrConc")
        .map(|value| parse(value, "LoadOrConc"))
        .transpose()?;
    let rows = children(node, "RC_Record")
        .map(|row| {
            Ok(RatingPoint {
                flow: opt_num(row, "Flow")?,
                load: opt_num(row, "Load")?,
                gradation: sparse_grains(child(row, "Gradations")?)?,
            })
        })
        .collect::<Result<Vec<_>, DecodeError>>()?;
    Ok(RatingCurve {
        load_or_concentration,
        rows,
    })
}

fn sediment_loads(node: Node<'_, '_>) -> Result<Vec<SedimentLoad>, DecodeError> {
    children(node, "Node")
        .map(|record| {
            let kind = match nonblank(child(record, "Load_Type")?, "Type") {
                None => LoadKind::Unspecified,
                Some("Equilibrium Load") => LoadKind::Equilibrium,
                Some("Rating Curve") => LoadKind::RatingCurve,
                Some(kind) => LoadKind::Other(kind.to_owned()),
            };
            // Keep legacy records in authored order. Geometry binding decides
            // whether a record participates in the current plan.
            let curve = children(record, "Rating_Curve")
                .next()
                .map(rating_curve)
                .transpose()?;
            let diversion = children(record, "Diversion")
                .next()
                .map(|node| boolean(node, "Flag"))
                .transpose()?;
            Ok(SedimentLoad {
                river: nonblank(record, "River").map(str::to_owned),
                reach: nonblank(record, "Reach").map(str::to_owned),
                river_station: nonblank(record, "RS").map(str::to_owned),
                junction: nonblank(record, "Junc").map(str::to_owned),
                boundary_line: nonblank(record, "BCLine").map(str::to_owned),
                kind,
                rating_curve: curve,
                diversion,
            })
        })
        .collect()
}

fn options(
    root: Node<'_, '_>,
    grain_classes: Node<'_, '_>,
) -> Result<SedimentOptions, DecodeError> {
    let sorting = child(root, "Sorting")?;
    let mixing = child(sorting, "Mixing_Options")?;
    let active = child(mixing, "Active_Layer")?;
    let hiding = child(mixing, "Hiding")?;
    let capacity = child(mixing, "Capacity_Partitioning")?;
    let routing = child(root, "Routing")?;
    let unit_weight = child(root, "Unit_Weight")?;
    let weights = child(unit_weight, "UW")?;
    let two_d = child(child(root, "TwoD_Sediment")?, "TwoD_Method")?;
    Ok(SedimentOptions {
        transport_function: label(child(root, "Transport")?, "Function")?,
        fall_velocity_method: label(child(root, "Fall_Vel")?, "Method")?,
        bed_shear_method: label(child(root, "Bed_Shear")?, "Method")?,
        density_method: int(grain_classes, "Density_Method")?,
        global_specific_gravity: num(child(root, "Specifc_Gravity")?, "SG")?,
        unit_weight_type: label(unit_weight, "UWType")?,
        sand_unit_weight: num(weights, "Sand")?,
        silt_unit_weight: num(weights, "Silt")?,
        clay_unit_weight: num(weights, "Clay")?,
        sorting_method: label(sorting, "Method")?,
        active_layer_method: label(active, "Method")?,
        active_layer_max_thickness: num(active, "Max_Thickness")?,
        active_layer_multiplier: num(child(active, "Multiplier")?, "X")?,
        exchange_increment_method: label(child(mixing, "Exchange_Increment")?, "Method")?,
        hiding_method: label(hiding, "Method")?,
        hiding_beta: num(child(hiding, "Hiding")?, "Beta")?,
        capacity_partition_method: int(capacity, "Method")?,
        capacity_partition_inflow: num(child(capacity, "Inflow")?, "Percentage")?,
        routing_method: int(routing, "Method")?,
        partition_method: int(child(routing, "Partition")?, "Method")?,
        adaptation_length: num(child(routing, "Adaptation")?, "L_tot")?,
        two_d: TwoDOptions {
            erodibility_mode: int(two_d, "TwoDEr")?,
            splash_method: int(two_d, "Splash")?,
            morphological_acceleration: num(two_d, "MorphAcc")?,
            slope_correction: num(two_d, "Slope_Corr")?,
            hindered_settling: boolean(two_d, "Hindered_Settling")?,
            blank_equilibrium: nonblank(two_d, "Blank_Equilibrium")
                .map(|value| flag(value, "Blank_Equilibrium"))
                .transpose()?,
            capacity_only: boolean(two_d, "Capacity_Only")?,
            simulation_components: int(two_d, "Simulation_Components")?,
            avalanching: boolean(two_d, "Avalanch_Flag")?,
            angle_of_repose: num(two_d, "Angle_Repose")?,
            max_iterations: int(two_d, "Max_Itteration")?,
            relaxation_factor: num(two_d, "Relaxation_Factor")?,
        },
    })
}

/// Decode the source XML format used by the stock Chippewa and Weise data.
///
/// This is an authored-input model. In particular, sparse grain percentages and
/// blank density metadata are preserved for downstream native-default mapping.
pub fn decode_sediment(xml: &str) -> Result<SedimentInput, DecodeError> {
    let doc = Document::parse(xml).map_err(|err| DecodeError(err.to_string()))?;
    let root = doc.root_element();
    if !root.has_tag_name("Data") {
        return Err(err("sediment XML root must be Data"));
    }
    let file_version = int(child(root, "File")?, "Version")?;
    if file_version != 6 {
        return Err(err(format!(
            "unsupported sediment XML file version {file_version}"
        )));
    }
    let file_info = child(root, "FileInfo")?;
    let grain_node = child(root, "Grain_Classes")?;
    let gradations = gradations(child(root, "Bed_Gradation")?)?;
    let bed_layer_groups = layer_groups(child(root, "Bed_Layer_Groups")?)?;
    let soils = soil_associations(child(root, "TwoD_Soil_Grad_Associations")?)?;
    validate_soils(&gradations, &bed_layer_groups, &soils)?;
    Ok(SedimentInput {
        file_version,
        authoring_version: label(file_info, "Version")?,
        title: label(file_info, "Title")?,
        grain_classes: grains(grain_node)?,
        gradations,
        bed_layer_groups,
        soils,
        loads: sediment_loads(child(root, "Load_Specification")?)?,
        options: options(root, grain_node)?,
    })
}

/// Decode plan sediment activation and retain the separate global and named 2D
/// equation controls. The effective solver equation requires native evidence.
pub fn decode_plan_controls(text: &str) -> Result<SedimentPlan, DecodeError> {
    let mut sediment_file = None;
    let mut run_sediment = None;
    let mut current_area = None;
    let mut global_equation = None;
    let mut area_equations = BTreeMap::new();
    for (key, value) in text.lines().filter_map(|line| line.split_once('=')) {
        let value = value.trim();
        match key.trim().trim_start_matches('\u{feff}') {
            "Sediment File" => {
                let [b's' | b'S', a, b] = value.as_bytes() else {
                    return Err(err(format!("invalid Sediment File reference {value:?}")));
                };
                if !a.is_ascii_digit() || !b.is_ascii_digit() || sediment_file.is_some() {
                    return Err(err(format!(
                        "invalid or duplicate Sediment File reference {value:?}"
                    )));
                }
                sediment_file = Some(value.to_owned());
            }
            "Run Sediment" => {
                if run_sediment.replace(flag(value, "Run Sediment")?).is_some() {
                    return Err(err("duplicate Run Sediment flag"));
                }
            }
            "UNET D2 Name" => {
                if value.is_empty() {
                    return Err(err("empty UNET D2 Name"));
                }
                current_area = Some(value);
            }
            "UNET D2 Equation" => {
                let equation = parse(value, "UNET D2 Equation")?;
                let previous = match current_area {
                    Some(area) => area_equations.insert(area.to_owned(), equation),
                    None => global_equation.replace(equation),
                };
                if previous.is_some() {
                    return Err(err("duplicate UNET D2 Equation within the same scope"));
                }
            }
            _ => {}
        }
    }
    Ok(SedimentPlan {
        run_sediment: run_sediment.ok_or_else(|| err("missing Run Sediment flag"))?,
        sediment_file: sediment_file.ok_or_else(|| err("missing Sediment File"))?,
        global_equation,
        area_equations,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn retains_scoped_equations() {
        let controls = decode_plan_controls(
            "Sediment File=s01\nRun Sediment=-1 \nUNET D2 Equation=1\n\
             UNET D2 Name=Perimeter 1\nUNET D2 Equation=0\n",
        )
        .unwrap();
        assert!(controls.run_sediment);
        assert_eq!(controls.sediment_file, "s01");
        assert_eq!(controls.global_equation, Some(1));
        assert_eq!(controls.area_equations["Perimeter 1"], 0);
    }

    #[test]
    fn distinguishes_blank_grains_from_authored_zero() {
        let doc = Document::parse(r#"<Gradation GC1="" GC2="0" GC20="100"/>"#).unwrap();
        let values = sparse_grains(doc.root_element()).unwrap();
        assert_eq!(values[0], None);
        assert_eq!(values[1], Some(0.0));
        assert_eq!(values[19], Some(100.0));
    }

    #[test]
    fn rejects_out_of_range_grain_index() {
        let doc = Document::parse(r#"<Gradation GC21="100"/>"#).unwrap();
        assert!(sparse_grains(doc.root_element()).is_err());
    }
}
