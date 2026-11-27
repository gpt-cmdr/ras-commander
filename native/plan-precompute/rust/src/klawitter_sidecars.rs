//! Legacy sidecars for the pinned Klawitter p01 fixture.

use crate::{
    R,
    davis_sidecars::{Profile, compile_synthetic_reach},
    invalid,
    sidecar::Sidecars,
};
use std::{fs, path::Path};

// The caller validates the authored and compiled source hashes for this profile.
pub(crate) fn compile(
    project: &Path,
    plan: &Path,
    geometry: &Path,
    geometry_hdf: &Path,
    flow: &Path,
) -> R<Sidecars> {
    let flow_text = fs::read_to_string(flow)?;
    let dss_hydrographs = flow_text
        .lines()
        .filter(|line| line.trim_end() == "Use DSS=True")
        .count();
    if dss_hydrographs != 5 {
        return Err(invalid("expected five active Klawitter DSS hydrographs").into());
    }
    compile_synthetic_reach(
        project,
        plan,
        geometry,
        geometry_hdf,
        Profile::Klawitter { dss_hydrographs },
    )
}
