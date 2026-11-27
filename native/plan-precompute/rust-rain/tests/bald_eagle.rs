use ras_plan_dss_rain::{Dss6Rain, RainResult, RainSource, SimulationWindow};
use sha2::{Digest, Sha256};
use std::{env, fs, path::PathBuf};

fn stock_inputs() -> RainResult<(PathBuf, RainSource, SimulationWindow)> {
    let root = env::var_os("RAS_BALD_EAGLE_FIXTURE")
        .map(PathBuf::from)
        .unwrap_or_else(|| {
            PathBuf::from(env!("CARGO_MANIFEST_DIR"))
                .join("../../../example_projects/BaldEagleCrkMulti2D")
        });
    let plan = fs::read_to_string(root.join("BaldEagleDamBrk.p06"))?;
    let flow = fs::read_to_string(root.join("BaldEagleDamBrk.u03"))?;
    let source = RainSource::parse(&flow)?;
    Ok((
        source.resolve(&root)?,
        source,
        SimulationWindow::parse(&plan)?,
    ))
}

#[test]
fn hec_2400_and_duplicate_fields() {
    let window = SimulationWindow::parse("Simulation Date=08Sep2018,2300,08Sep2018,2400").unwrap();
    assert_eq!(window.end().to_string(), "2018-09-09 00:00:00");
    assert!(SimulationWindow::parse("Simulation Date=08Sep2018,2300,08Sep2018,2401").is_err());
    assert!(SimulationWindow::parse("Simulation Date=08Sep2018,2400,09Sep2018,0000").is_err());
    assert!(
        SimulationWindow::parse("Simulation Date=08Sep2018,2300,08Sep2018,2400\nSimulation Date=x")
            .is_err()
    );
}

#[test]
#[ignore = "requires the stock Bald Eagle example and its DSS file"]
fn bald_eagle_p06_source_and_native_event_reference() -> RainResult<()> {
    let (path, source, window) = stock_inputs()?;
    assert_eq!(source.family, ["SHG", "MARFC", "PRECIP", "NEXRAD"]);
    let rain = Dss6Rain::open(&path, source.clone(), window)?;
    assert_eq!(rain.intervals().len(), 120);
    assert_eq!(rain.intervals().next().unwrap().start, window.start());
    assert_eq!(rain.intervals().last().unwrap().end, window.end());

    let rain = Dss6Rain::open_with_neighbors(&path, source, window, 2, 0)?;
    assert_eq!(rain.intervals().len(), 122);
    let mut timestamp_hash = Sha256::new();
    let mut values_hash = Sha256::new();
    let mut first = None;
    let mut last = None;
    let mut buffer = Vec::new();
    let receipt = rain.decode_p06_event(|timestamp, values| {
        first.get_or_insert(*timestamp);
        last = Some(*timestamp);
        timestamp_hash.update(timestamp);
        buffer.clear();
        buffer.extend(values.iter().flat_map(|value| value.to_le_bytes()));
        values_hash.update(&buffer);
        Ok(())
    })?;
    assert_eq!(receipt.grid.source_units, "mm");
    assert_eq!([receipt.grid.nx, receipt.grid.ny], [515, 522]);
    assert_eq!(receipt.grid.lower_left_cell, [548, 758]);
    assert_eq!(receipt.grid.interval_seconds, 3600);
    assert_eq!(receipt.grid.cell_size, 2000.0);
    assert_eq!(first, Some(*b"08Sep2018 23:00:00.000"));
    assert_eq!(last, Some(*b"14Sep2018 00:00:00.000"));
    assert_eq!(
        format!("{:x}", timestamp_hash.finalize()),
        "493b74c8ba5d2f3b5624f92457bbc18c70b43e7817e7cd55577faf4469435b34"
    );
    assert_eq!(
        format!("{:x}", values_hash.finalize()),
        "a89fec6f7b94d7d5fd26103a9ac0cfb1aaf52ad80a7a461375bfb420f9c3b9e2"
    );
    Ok(())
}
