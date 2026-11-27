use ras_plan_sediment::{LoadKind, decode_plan_controls, decode_sediment};
use std::{env, fs};

fn main() -> Result<(), Box<dyn std::error::Error>> {
    let args: Vec<_> = env::args_os().skip(1).collect();
    let [fixture, plan, sediment] = args.as_slice() else {
        return Err("usage: fixture_inventory chippewa|weise PLAN SEDIMENT".into());
    };
    let plan = decode_plan_controls(&fs::read_to_string(plan)?)?;
    let input = decode_sediment(&fs::read_to_string(sediment)?)?;
    assert!(plan.run_sediment);
    assert_eq!(plan.sediment_file, "s01");
    assert_eq!(input.options.transport_function, "Wu");
    assert_eq!(input.options.sorting_method, "Active Layer");
    assert_eq!(input.options.fall_velocity_method, "Soulsby");
    assert_eq!(input.grain_classes[0].name, "Clay");
    assert_eq!(input.grain_classes[19].name, "LB");

    let equilibrium: Vec<_> = input
        .loads
        .iter()
        .filter(|load| load.kind == LoadKind::Equilibrium)
        .filter_map(|load| load.boundary_line.as_deref())
        .collect();
    match fixture.to_str() {
        Some("chippewa") => {
            assert_eq!(plan.global_equation, Some(1));
            assert_eq!(plan.area_equations.get("Perimeter 1"), Some(&0));
            assert_eq!(input.gradations.len(), 3);
            assert_eq!(input.bed_layer_groups.len(), 2);
            assert_eq!(input.soils.len(), 3);
            assert_eq!(input.soils[2].gradation_or_layer_group, "IslandLayers");
            assert_eq!(input.grain_classes[0].specific_gravity, None);
            assert_eq!(input.grain_classes[0].porosity, None);
            assert_eq!(input.options.two_d.morphological_acceleration, 1.0);
            assert_eq!(input.loads.len(), 7);
            assert_eq!(equilibrium, ["Upstream"]);
        }
        Some("weise") => {
            assert_eq!(plan.global_equation, Some(0));
            assert_eq!(plan.area_equations.get("2DArea"), Some(&1));
            assert_eq!(input.gradations.len(), 1);
            assert!(input.bed_layer_groups.is_empty());
            assert_eq!(input.soils.len(), 1);
            assert_eq!(input.soils[0].gradation_or_layer_group, "Bed Gradation");
            assert_eq!(input.grain_classes[0].specific_gravity, Some(2.65));
            assert_eq!(input.grain_classes[0].porosity, Some(0.82));
            assert_eq!(input.options.two_d.morphological_acceleration, 12.5);
            assert_eq!(input.loads.len(), 1);
            assert_eq!(equilibrium, ["Downstream"]);
        }
        _ => return Err("fixture must be chippewa or weise".into()),
    }
    println!(
        "{}: {} grains, {} gradations, {} layer groups, {} soils, {} source loads, equilibrium on {:?}; global equation {:?}, area equations {:?}",
        input.title,
        input.grain_classes.len(),
        input.gradations.len(),
        input.bed_layer_groups.len(),
        input.soils.len(),
        input.loads.len(),
        equilibrium,
        plan.global_equation,
        plan.area_equations,
    );
    Ok(())
}
