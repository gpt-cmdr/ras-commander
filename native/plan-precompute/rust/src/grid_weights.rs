use crate::geometry_source::{Result, cell_count, error, trim_field};
use hdf5_reader::Hdf5File as File;
use serde_json::json;
use std::{
    fs,
    io::{BufWriter, Write},
    path::Path,
};

mod projection;
use projection::Projection;

const AREA: &str = "BaldEagleCr";
const COLS: usize = 515;
const ROWS: usize = 522;
const SPACING: f64 = 2000.0;
const LEFT: f64 = 1_096_000.0;
const TOP: f64 = 2_560_000.0;
const SOURCE: &str = "+proj=lcc +lat_0=40.1666666666667 +lon_0=-77.75 +lat_1=40.8833333333333 +lat_2=41.95 +x_0=600000 +y_0=0 +ellps=GRS80 +units=us-ft";
const GRID: &str = "+proj=aea +lat_0=23 +lon_0=-96 +lat_1=29.5 +lat_2=45.5 +ellps=GRS80 +units=m";

fn source_coordinates(file: &File, item: &str) -> Result<Vec<[f64; 2]>> {
    let data = file.dataset(&format!("/Geometry/2D Flow Areas/{AREA}/{item}"))?;
    if !matches!(data.shape(), [_, 2]) {
        return Err(error(format!("invalid coordinate shape for {item}")).into());
    }
    let coords = data.read_array::<f64>()?;
    let out = coords
        .as_slice()
        .ok_or_else(|| error("noncontiguous coordinates"))?
        .as_chunks::<2>()
        .0
        .iter()
        .map(|a| [a[0], a[1]])
        .collect();
    Ok(out)
}

fn midpoint(points: &[[f64; 2]], pair: &[i32]) -> Result<[f64; 2]> {
    let locate = |index: i32| {
        usize::try_from(index)
            .ok()
            .and_then(|i| points.get(i))
            .ok_or_else(|| error("face references an invalid point"))
    };
    let [x0, y0] = locate(pair[0])?;
    let [x1, y1] = locate(pair[1])?;
    Ok([(x0 + x1) * 0.5, (y0 + y1) * 0.5])
}

fn shape_coefficients(u: f64, v: f64) -> [f64; 4] {
    let uv = u * v;
    [
        1.0 - u - v + uv,
        1.0 + u - v - uv,
        1.0 + u + v + uv,
        1.0 - u + v - uv,
    ]
}

// The native raster computes weights through a quadrilateral coordinate
// inversion. Although normalized fractions are equivalent algebraically
// on square cells, they change rounding near f32 weight boundaries.
fn quadrilateral_weights(x: f64, y: f64, left: f64, top: f64) -> Result<[f32; 4]> {
    let right = left + SPACING;
    let bottom = top - SPACING;
    let (mut u, mut v) = (0.0, 0.0);
    for _ in 0..=1000 {
        let [tl, tr, br, bl] = shape_coefficients(u, v);
        let estimated_x = 0.25 * (tl * left + tr * right + br * right + bl * left);
        let estimated_y = 0.25 * (tl * top + tr * top + br * bottom + bl * bottom);

        // For the axis-aligned square the Jacobian has no cross terms.
        // Keep the two edge contributions and the 2x2 solve's evaluation order.
        let dx_du = (1.0 - v) * 0.25 * SPACING + (1.0 + v) * 0.25 * SPACING;
        let dy_dv = (1.0 - u) * 0.25 * -SPACING + (1.0 + u) * 0.25 * -SPACING;
        let determinant = dx_du * dy_dv;
        let du = (x - estimated_x) * dy_dv / determinant;
        let dv = dx_du * (y - estimated_y) / determinant;
        u += du;
        v += dv;

        if du.abs() < 1.0e-6 && dv.abs() < 1.0e-6 {
            let [tl, tr, br, _] = shape_coefficients(u, v).map(|value| 0.25 * value);
            let bl = 1.0 - tl - tr - br;
            return Ok([tl as f32, tr as f32, bl as f32, br as f32]);
        }
    }
    Err(error("Bald Eagle raster interpolation did not converge").into())
}

fn bilinear(x: f64, y: f64) -> Result<([i32; 4], [f32; 4])> {
    let col = ((x - LEFT) / SPACING - 0.5).floor();
    let row = ((TOP - y) / SPACING - 0.5).floor();
    if !(0.0..=(COLS - 2) as f64).contains(&col) || !(0.0..=(ROWS - 2) as f64).contains(&row) {
        return Err(error("Bald Eagle interpolation point lies outside grid interior").into());
    }
    let i = (row as usize * COLS + col as usize) as i32;
    let left = LEFT + (col + 0.5) * SPACING;
    let top = TOP - (row + 0.5) * SPACING;
    Ok((
        [i, i + 1, i + COLS as i32, i + COLS as i32 + 1],
        quadrilateral_weights(x, y, left, top)?,
    ))
}

fn pack(path: &Path, label: &str, points: &[[f64; 2]], projection: &Projection) -> Result<()> {
    let create = |suffix: &str| {
        fs::File::create(path.join(format!("{label}-{suffix}.bin"))).map(BufWriter::new)
    };
    let mut indexes = create("indexes")?;
    let mut info = create("info")?;
    let mut weights = create("weights")?;
    for (row, point) in points.iter().copied().enumerate() {
        let [x, y] = projection.transform(point)?;
        let (cells, values) = bilinear(x, y)?;
        info.write_all(
            &i32::try_from(row.checked_mul(4).ok_or_else(|| error("row overflow"))?)?.to_le_bytes(),
        )?;
        info.write_all(&4i32.to_le_bytes())?;
        for cell in cells {
            indexes.write_all(&cell.to_le_bytes())?;
        }
        for value in values {
            weights.write_all(&value.to_le_bytes())?;
        }
    }
    indexes.flush()?;
    info.flush()?;
    weights.flush()?;
    Ok(())
}

/// Maps the stock Bald Eagle g09 mesh to the p06 DSS grid.
pub fn export(input: &Path, destination: &Path) -> Result<()> {
    let file = File::open(input)?;
    let root = file.root_group()?;
    let projection = root.attribute("Projection")?;
    let wkt = trim_field(&projection.raw_data)?;
    let required = [
        "NAD_1983_StatePlane_Pennsylvania_North_FIPS_3701_Feet",
        "GRS_1980",
        "1968500.0",
        "-77.75",
        "40.88333333333333",
        "41.95",
        "40.16666666666666",
        "0.304800609601219",
    ];
    if required.iter().any(|value| !wkt.contains(value)) {
        return Err(error("project does not use the supported Bald Eagle projection").into());
    }
    let mut centers = source_coordinates(&file, "Cells Center Coordinate")?;
    let physical = cell_count(&file, AREA)?;
    if physical > centers.len() {
        return Err(error("physical cell count exceeds geometry centers").into());
    }
    centers.truncate(physical);
    let points = source_coordinates(&file, "FacePoints Coordinate")?;
    let data = file.dataset(&format!(
        "/Geometry/2D Flow Areas/{AREA}/Faces FacePoint Indexes"
    ))?;
    if !matches!(data.shape(), [_, 2]) {
        return Err(error("invalid face index array shape").into());
    }
    let refs = data.read_array::<i32>()?;
    let faces = refs
        .as_slice()
        .ok_or_else(|| error("noncontiguous faces"))?
        .as_chunks::<2>()
        .0
        .iter()
        .map(|pair| midpoint(&points, pair))
        .collect::<Result<Vec<_>>>()?;
    let projection = Projection::new();
    fs::create_dir(destination)?;
    pack(destination, "cell", &centers, &projection)?;
    pack(destination, "face", &faces, &projection)?;
    let receipt = json!({
        "area": AREA, "cell_count": physical, "face_count": faces.len(),
        "rainfall_grid": {"columns": COLS, "rows": ROWS, "cell_size_m": SPACING,
            "left_m": LEFT, "top_m": TOP},
        "source_proj": SOURCE, "grid_proj": GRID,
        "layout": "little endian i32 indexes, i32 offset-count pairs, f32 weights",
    });
    fs::write(
        destination.join("weights.json"),
        serde_json::to_vec_pretty(&receipt)?,
    )?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn retains_quadrilateral_rounding_near_grid_line() {
        let left = LEFT + 0.5 * SPACING;
        let top = TOP - 0.5 * SPACING;
        let x = left + 1001.25;
        let y = top.next_down();
        let (indexes, weights) = bilinear(x, y).unwrap();
        assert_eq!(indexes, [0, 1, COLS as i32, COLS as i32 + 1]);
        // The bottom weights retain the reference-coordinate round trip.
        assert_eq!(
            weights.map(f32::to_bits),
            [0x3effae14, 0x3f0028f6, 0x2a02e7fc, 0x2a033804]
        );
    }
}
