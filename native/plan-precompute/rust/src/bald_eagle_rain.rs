//! Gridded precipitation HDF projection for the Bald Eagle p06 profile.

use crate::{Encoder, F32, I32, R, dataset, grid_weights, group, invalid, source::ProjectSources};
use ras_plan_dss_rain::{Dss6Rain, RainSource, SimulationWindow};
use serde_json::{Value, json};
use std::{
    fs::{self, File},
    io::{BufWriter, Write},
};

const METEOROLOGY: &str = "/Event Conditions/Meteorology";
const PRECIPITATION: &str = "/Event Conditions/Meteorology/Precipitation";
const RAIN_PAYLOADS: &str = "rain-p06";
const F64: &str = "030011203f000800000000004000340b0034ff030000";
const S22: &str = "03001300000016000000";
const METEOROLOGY_ATTRIBUTES: &str = concat!(
    "0300160200004a0000005661726961626c650000000000000000000000000000000000000000",
    "0000000000000000000000000000000000000000130000002000000047726f75700000002000",
    "000000000000000000000000000000000000000000000000000000000000130000002a000000"
);
const NATIVE_SHG_WKT: &str = concat!(
    "PROJCS[\"USA_Contiguous_Albers_Equal_Area_Conic_USGS_version\",GEOGCS[\"NAD83\",",
    "DATUM[\"North_American_Datum_1983\",SPHEROID[\"GRS 1980\",6378137,298.257222101,",
    "AUTHORITY[\"EPSG\",\"7019\"]],AUTHORITY[\"EPSG\",\"6269\"]],PRIMEM[\"Greenwich\",0],",
    "UNIT[\"Degree\",0.0174532925199433]],PROJECTION[\"Albers_Conic_Equal_Area\"],",
    "PARAMETER[\"latitude_of_center\",23],PARAMETER[\"longitude_of_center\",-96],",
    "PARAMETER[\"standard_parallel_1\",29.5],PARAMETER[\"standard_parallel_2\",45.5],",
    "PARAMETER[\"false_easting\",0],PARAMETER[\"false_northing\",0],",
    "UNIT[\"metre\",1,AUTHORITY[\"EPSG\",\"9001\"]],AXIS[\"Easting\",EAST],AXIS[\"Northing\",NORTH]]"
);

fn file_dataset(name: &str, payload: &str, data_type: &str, size: usize, shape: &[usize]) -> Value {
    dataset(
        json!({
            "name": name, "data": format!("{RAIN_PAYLOADS}/{payload}"), "dtype_hex": data_type,
            "size": size, "shape": shape,
        }),
        vec![],
    )
}

fn scalar_f64(encoder: &mut Encoder<'_>, name: &str, value: f64) -> R<Value> {
    encoder.data(name, None, F64, 8, &value.to_le_bytes())
}

fn validate_grid(layout: &ras_plan_dss_rain::GridLayout) -> R<()> {
    let Some(albers) = layout.albers.as_ref() else {
        return Err(invalid("Bald Eagle p06 requires the Albers precipitation grid").into());
    };
    if [layout.nx, layout.ny] != [515, 522]
        || layout.cell_size != 2000.0
        || layout.lower_left_cell != [548, 758]
        || layout.cell_zero_origin != [0.0, 0.0]
        || albers.datum != 2
        || !albers.units.eq_ignore_ascii_case("meters")
        || albers.first_standard_parallel != 29.5
        || albers.second_standard_parallel != 45.5
        || albers.central_meridian != -96.0
        || albers.latitude_of_projection_origin != 23.0
        || albers.false_easting != 0.0
        || albers.false_northing != 0.0
    {
        return Err(invalid("unsupported Bald Eagle precipitation grid layout").into());
    }
    Ok(())
}

pub fn append(encoder: &mut Encoder<'_>, schema: &mut Value, sources: &ProjectSources) -> R<()> {
    if sources.plan_number != "06" || sources.geometry_number != "09" || !sources.english {
        return Err(invalid(
            "rain projection requires the English-unit Bald Eagle p06/g09 profile",
        )
        .into());
    }
    let path = sources
        .gridded_dss
        .as_ref()
        .ok_or_else(|| invalid("missing gridded DSS source"))?;
    let selector = RainSource::parse(&fs::read_to_string(&sources.unsteady)?)
        .map_err(|err| invalid(&err.to_string()))?;
    let window = SimulationWindow::parse(&fs::read_to_string(&sources.plan)?)
        .map_err(|err| invalid(&err.to_string()))?;
    let rain = Dss6Rain::open_with_neighbors(path, selector, window, 2, 0)
        .map_err(|err| invalid(&err.to_string()))?;

    let payloads = encoder.dir.join(RAIN_PAYLOADS);
    fs::create_dir(&payloads)?;
    let mut timestamps = BufWriter::new(File::create(payloads.join("timestamps.bin"))?);
    let mut values = BufWriter::new(File::create(payloads.join("values.bin"))?);
    let event = rain
        .decode_p06_event(|timestamp, row| {
            timestamps.write_all(timestamp)?;
            for &value in row {
                values.write_all(&value.to_le_bytes())?;
            }
            Ok(())
        })
        .map_err(|err| invalid(&err.to_string()))?;
    timestamps.flush()?;
    values.flush()?;
    validate_grid(&event.grid)?;
    fs::write(
        payloads.join("values-fill.bin"),
        0xffc0_0000u32.to_le_bytes(),
    )?;

    let width = event.grid.nx;
    let height = event.grid.ny;
    let spacing = f64::from(event.grid.cell_size);
    let left = f64::from(event.grid.lower_left_cell[0]) * spacing;
    let top = (f64::from(event.grid.lower_left_cell[1]) + height as f64) * spacing;
    let attrs = vec![
        encoder.string("DSS Filename", &[&event.source.authored_filename], false)?,
        encoder.string(
            "DSS Pathname",
            &[&event.source.representative_pathname],
            false,
        )?,
        encoder.string("Data Type", &["per-cum"], false)?,
        encoder.data(
            "Interpolation Method",
            None,
            "03001300000001000000",
            1,
            &[0],
        )?,
        encoder.string("Mode", &["Gridded"], false)?,
        encoder.string("Projection", &[NATIVE_SHG_WKT], false)?,
        scalar_f64(encoder, "Raster Cellsize", spacing)?,
        encoder.i32s("Raster Cols", &[i32::try_from(width)?], false)?,
        scalar_f64(encoder, "Raster Left", left)?,
        encoder.i32s("Raster Rows", &[i32::try_from(height)?], false)?,
        scalar_f64(encoder, "Raster Top", top)?,
        encoder.string("Source", &["DSS"], false)?,
        encoder.string("Units", &["in"], false)?,
    ];

    let weights_path = payloads.join("weights");
    grid_weights::export(&sources.geometry_hdf, &weights_path)?;
    let weights: Value = serde_json::from_slice(&fs::read(weights_path.join("weights.json"))?)?;
    let area = weights["area"]
        .as_str()
        .ok_or_else(|| invalid("missing grid area"))?;
    let area_group = format!("{PRECIPITATION}/2D Flow Areas/{area}");

    let groups = schema["groups"]
        .as_array_mut()
        .ok_or_else(|| invalid("missing HDF groups"))?;
    if groups.iter().any(|item| {
        item["name"]
            .as_str()
            .is_some_and(|name| name.starts_with(METEOROLOGY))
    }) {
        return Err(invalid("meteorology groups already exist in the HDF schema").into());
    }
    groups.extend([
        group(METEOROLOGY, vec![]),
        group(PRECIPITATION, attrs),
        group(&format!("{PRECIPITATION}/2D Flow Areas"), vec![]),
        group(&area_group, vec![]),
    ]);
    let arrays = schema["datasets"]
        .as_array_mut()
        .ok_or_else(|| invalid("missing HDF datasets"))?;

    let mut met = [0u8; 74];
    met[..13].copy_from_slice(b"Precipitation");
    met[32..].copy_from_slice(PRECIPITATION.trim_start_matches('/').as_bytes());
    let mut metadata = dataset(
        encoder.data(
            &format!("{METEOROLOGY}/Attributes"),
            Some(vec![1]),
            METEOROLOGY_ATTRIBUTES,
            74,
            &met,
        )?,
        vec![],
    );
    metadata["max_shape"] = json!([u64::MAX]);
    arrays.push(metadata);

    let row_count = event.intervals.len();
    arrays.push(file_dataset(
        &format!("{PRECIPITATION}/Timestamp"),
        "timestamps.bin",
        S22,
        22,
        &[row_count],
    ));
    let cols = width * height;
    let mut grid_values = file_dataset(
        &format!("{PRECIPITATION}/Values"),
        "values.bin",
        F32,
        4,
        &[row_count, cols],
    );
    grid_values["chunks"] = json!([10, cols]);
    grid_values["max_shape"] = json!([u64::MAX, u64::MAX]);
    grid_values["fill"] = json!(format!("{RAIN_PAYLOADS}/values-fill.bin"));
    arrays.push(grid_values);

    for (kind, stem, count_key) in [
        ("Cell", "cell", "cell_count"),
        ("Face", "face", "face_count"),
    ] {
        let count = usize::try_from(
            weights[count_key]
                .as_u64()
                .ok_or_else(|| invalid("missing grid point count"))?,
        )?;
        let packed = count
            .checked_mul(4)
            .ok_or_else(|| invalid("grid point count overflow"))?;
        for (name, suffix, data_type, shape) in [
            ("Indexes", "indexes", I32, vec![packed]),
            ("Info", "info", I32, vec![count, 2]),
            ("Weights", "weights", F32, vec![packed]),
        ] {
            arrays.push(file_dataset(
                &format!("{area_group}/{kind} {name}"),
                &format!("weights/{stem}-{suffix}.bin"),
                data_type,
                4,
                &shape,
            ));
        }
    }
    Ok(())
}
