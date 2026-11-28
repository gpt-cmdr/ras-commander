//! Inverse ellipsoidal Lambert and forward Albers for the stock Bald Eagle grid.
//!
//! HEC-RAS 7.0.1's bundled PROJ 6.2.1 normalizes the model WKT to
//! canonical metre offsets and decimal-degree parameters before projecting.
//! The evaluation order follows the projection conventions in PROJ 6.2.1
//! (src/projections/lcc.cpp, src/projections/aea.cpp, src/phi2.cpp).
//! The compiler implements this local transformation without loading GDAL.

use crate::geometry_source::{Result, error};
use std::f64::consts::FRAC_PI_2;

const SEMIMAJOR_M: f64 = 6_378_137.0;
const FLATTENING: f64 = 1.0 / 298.257222101;
const ECCENTRICITY_SQUARED: f64 = 2.0 * FLATTENING - FLATTENING * FLATTENING;
const US_SURVEY_FOOT_M: f64 = 1200.0 / 3937.0;
const LAMBERT_EASTING_M: f64 = 600_000.0;

#[derive(Clone, Copy)]
struct Cone {
    central_meridian: f64,
    exponent: f64,
    constant: f64,
    origin_radius: f64,
}

pub(super) struct Projection {
    eccentricity: f64,
    lambert: Cone,
    albers: Cone,
}

fn parallel_scale(latitude: f64) -> f64 {
    let sine = latitude.sin();
    latitude.cos() / (1.0 - ECCENTRICITY_SQUARED * sine * sine).sqrt()
}

fn isometric_t(latitude: f64, eccentricity: f64) -> f64 {
    let esin = eccentricity * latitude.sin();
    let half_colatitude = 0.5 * (FRAC_PI_2 - latitude);
    half_colatitude.tan() / ((1.0 - esin) / (1.0 + esin)).powf(0.5 * eccentricity)
}

fn authalic_q(latitude: f64, eccentricity: f64) -> f64 {
    let sine = latitude.sin();
    let esin = eccentricity * sine;
    let ratio = (1.0 - esin) / (1.0 + esin);
    (1.0 - ECCENTRICITY_SQUARED) * (sine / (1.0 - esin * esin) - (0.5 / eccentricity) * ratio.ln())
}

impl Projection {
    pub(super) fn new() -> Self {
        let e = ECCENTRICITY_SQUARED.sqrt();

        let lower = 40.8833333333333_f64.to_radians();
        let upper = 41.95_f64.to_radians();
        let origin = 40.1666666666667_f64.to_radians();
        let m = parallel_scale(lower);
        let t = isometric_t(lower, e);
        let n = (m / parallel_scale(upper)).ln() / (t / isometric_t(upper, e)).ln();
        let c = m * t.powf(-n) / n;
        let lambert = Cone {
            central_meridian: -77.75_f64.to_radians(),
            exponent: n,
            constant: c,
            origin_radius: c * isometric_t(origin, e).powf(n),
        };

        let lower = 29.5_f64.to_radians();
        let upper = 45.5_f64.to_radians();
        let m1 = parallel_scale(lower);
        let m2 = parallel_scale(upper);
        let q1 = authalic_q(lower, e);
        let n = (m1 * m1 - m2 * m2) / (authalic_q(upper, e) - q1);
        let c = m1 * m1 + n * q1;
        let albers = Cone {
            central_meridian: -96.0_f64.to_radians(),
            exponent: n,
            constant: c,
            origin_radius: (1.0 / n) * (c - n * authalic_q(23.0_f64.to_radians(), e)).sqrt(),
        };
        Self {
            eccentricity: e,
            lambert,
            albers,
        }
    }

    pub(super) fn transform(&self, [x, y]: [f64; 2]) -> Result<[f64; 2]> {
        let e = self.eccentricity;
        let lcc = self.lambert;
        let aea = self.albers;
        let reciprocal_axis = 1.0 / SEMIMAJOR_M;
        let x = (x * US_SURVEY_FOOT_M - LAMBERT_EASTING_M) * reciprocal_axis;
        let y = lcc.origin_radius - (y * US_SURVEY_FOOT_M) * reciprocal_axis;
        let t = (x.hypot(y) / lcc.constant).powf(1.0 / lcc.exponent);
        let mut latitude = FRAC_PI_2 - 2.0 * t.atan();
        for _ in 0..15 {
            let esin = e * latitude.sin();
            let ratio = ((1.0 - esin) / (1.0 + esin)).powf(0.5 * e);
            let change = FRAC_PI_2 - 2.0 * (t * ratio).atan() - latitude;
            latitude += change;
            if change.abs() <= 1.0e-10 {
                let longitude = x.atan2(y) / lcc.exponent + lcc.central_meridian;
                let angle = (longitude - aea.central_meridian) * aea.exponent;
                let radius = (1.0 / aea.exponent)
                    * (aea.constant - aea.exponent * authalic_q(latitude, e)).sqrt();
                return Ok([
                    (radius * angle.sin()) * SEMIMAJOR_M,
                    (aea.origin_radius - radius * angle.cos()) * SEMIMAJOR_M,
                ]);
            }
        }
        Err(error("Bald Eagle inverse Lambert latitude did not converge").into())
    }
}
