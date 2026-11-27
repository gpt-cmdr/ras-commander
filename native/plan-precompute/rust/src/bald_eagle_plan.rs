use crate::{Encoder, R, breach, dataset, from_hex, group, invalid, source::ProjectSources, value};
use chrono::NaiveDateTime;
use serde_json::Value;
use std::{fs, path::Path};

pub fn require_profile(source: &ProjectSources, manifest: &Value) -> R<()> {
    let (plan_hash, flow_hash, compiled_hash) = match source.plan_number.as_str() {
        "03" => (
            "8712e10ae157ac0e3858380aa4232e245d3138c1544df695dbccb37b20106306",
            "117bf048509c17d3a86bfb7532f0ef398d1ecca5a4309a7328db370e436ab2bc",
            "888b00f8043dbe870d27298a6b166db96a4288c320d9b083cd0eafb7fcef46fc",
        ),
        "06" if source.gridded_dss.is_none() => (
            "ed94f25d12b5b7dab59f967e0ef4c146dc9405cb93a05646bfc46b84b8af15b2",
            "a393b4da48e2ca80415052678b688edf0a86267ecdf91848a13e70b1864bf9bc",
            "be8e8a3c86293a1648b5e6f6102d22fe08124fc186663f68ecdc1925abfc9586",
        ),
        "06" => (
            "b3bd08e6655ad8f57d4fe850a49fff4878dc12e1eb55dff1b91bc61c83934597",
            "e98a06ee762681d2414cb34c3e2fd6e9dc999c1baa3eedec3005d9c6ac899f5b",
            "6b2cef84eddddc65bf60da93489aa1bfcc907a5187ab892f0cbc0b078b8ac7d3",
        ),
        _ => return Err(invalid("unsupported Bald Eagle plan").into()),
    };
    let roles = [
        (
            "project",
            "a112974c1216382971d60926aaf5f1d0324a4b3da0fe0309bd58e8d13f61a082",
        ),
        (
            "geometry",
            "8666056c38dfc0edfebdd27dcfd165495d37875c25ea034ec814dbd25eabe3d5",
        ),
        ("plan", plan_hash),
        ("unsteady", flow_hash),
        ("geometry_hdf", compiled_hash),
        (
            "projection",
            "2a9f311e4f888ebb17c49fb71d1152dbc9f993378f38eda19f2fb107944a9cc4",
        ),
    ];
    for (role, expected) in roles {
        if manifest["inputs"][role]["sha256"] != expected {
            return Err(invalid(&format!(
                "unsupported Bald Eagle source revision for {role}"
            ))
            .into());
        }
    }
    if source.gridded_dss.is_some()
        && manifest["inputs"]["precipitation_dss"]["sha256"]
            != "ef3af14c1f344dc33fa4b502fad4aaa510b22d5cccde7359827c410e7293f305"
    {
        return Err(invalid("unsupported Bald Eagle precipitation DSS revision").into());
    }
    Ok(())
}

fn get_name(path: &Path) -> R<&str> {
    path.file_name()
        .and_then(|name| name.to_str())
        .ok_or_else(|| invalid("invalid filename encoding").into())
}

pub(crate) fn profile_attrs(encoder: &mut Encoder<'_>, data: &Value) -> R<Vec<Value>> {
    data.as_array()
        .ok_or_else(|| invalid("invalid native profile"))?
        .iter()
        .map(|item| {
            let str_field = |key| item[key].as_str().ok_or_else(|| invalid(key));
            let shape = serde_json::from_value(item["shape"].clone())?;
            encoder.data(
                str_field("name")?,
                shape,
                str_field("dtype_hex")?,
                item["size"]
                    .as_u64()
                    .ok_or_else(|| invalid("invalid native default width"))?
                    as usize,
                &from_hex(str_field("hex")?)?,
            )
        })
        .collect()
}

pub fn append(
    encoder: &mut Encoder<'_>,
    schema: &mut Value,
    sources: &ProjectSources,
    start: NaiveDateTime,
    end: NaiveDateTime,
) -> R<()> {
    let project = fs::read_to_string(&sources.project)?;
    let plan = fs::read_to_string(&sources.plan)?;
    let geom = fs::read_to_string(&sources.geometry)?;
    let flow = fs::read_to_string(&sources.unsteady)?;
    let profile: Value = serde_json::from_str(if sources.plan_number == "03" {
        include_str!("bald_eagle_p03_profile.json")
    } else {
        include_str!("bald_eagle_p06_profile.json")
    })?;
    let title = value(&plan, "Plan Title")?;
    let start = start.format("%d%b%Y %H:%M:%S").to_string();
    let end = end.format("%d%b%Y %H:%M:%S").to_string();
    let window = format!("{start} to {end}");
    let plan_info = [
        (
            "Project Filename",
            sources
                .project
                .to_str()
                .ok_or_else(|| invalid("invalid project path"))?,
        ),
        ("Project Title", value(&project, "Proj Title")?),
        ("Plan Filename", get_name(&sources.plan)?),
        ("Plan Name", title),
        ("Plan Title", title),
        ("Plan ShortID", value(&plan, "Short Identifier")?),
        ("Geometry Filename", get_name(&sources.geometry)?),
        ("Geometry Title", value(&geom, "Geom Title")?),
        ("Flow Filename", get_name(&sources.unsteady)?),
        ("Flow Title", value(&flow, "Flow Title")?),
        (
            "Computation Time Step Base",
            value(&plan, "Computation Interval")?,
        ),
        ("Base Output Interval", value(&plan, "Mapping Interval")?),
        ("Simulation Start Time", start.as_str()),
        ("Simulation End Time", end.as_str()),
        ("Time Window", window.as_str()),
    ];
    let mut info = plan_info
        .into_iter()
        .map(|(key, v)| encoder.string(key, &[v], false))
        .collect::<R<Vec<_>>>()?;
    info.extend(profile_attrs(encoder, &profile["courant"])?);
    let parameters = profile_attrs(encoder, &profile["parameters"])?;
    let events = vec![
        encoder.string("Completed Successfully", &["True"], false)?,
        encoder.string("Date Processed", &["1/1/2000 12:00:00 AM"], false)?,
    ];
    let groups = schema["groups"]
        .as_array_mut()
        .ok_or_else(|| invalid("missing groups"))?;
    groups.extend([
        group("/Plan Data", vec![]),
        group("/Plan Data/Plan Information", info),
        group("/Plan Data/Plan Parameters", parameters),
        group("/Plan Data/Breach Data", vec![]),
        group("/Event Conditions", events),
    ]);
    let parsed = breach::parse_breaches(&plan, &geom).map_err(|e| invalid(&e))?;
    let widths: Vec<_> = parsed
        .iter()
        .filter(|b| b.enabled)
        .map(|b| b.geometry.bottom_width)
        .collect();
    let slopes: Vec<_> = parsed
        .iter()
        .filter(|b| b.enabled)
        .flat_map(|b| [b.geometry.left_slope, b.geometry.right_slope])
        .collect();
    let names: Vec<_> = parsed
        .iter()
        .filter(|b| b.enabled)
        .map(breach::Breach::metadata_name)
        .collect();
    let names: Vec<_> = names.iter().map(String::as_str).collect();
    let items = [
        encoder.f32s(
            "/Plan Data/Breach Data/Bottom Widths",
            &widths,
            Some(vec![widths.len()]),
        )?,
        encoder.string("/Plan Data/Breach Data/Names", &names, true)?,
        encoder.f32s(
            "/Plan Data/Breach Data/Side Slopes",
            &slopes,
            Some(vec![widths.len(), 2]),
        )?,
        encoder.data(
            "/Plan Data/Plan Information/Debug Commands",
            Some(vec![3]),
            "03001300000001000000",
            1,
            &[0; 3],
        )?,
    ];
    let datasets = schema["datasets"]
        .as_array_mut()
        .ok_or_else(|| invalid("missing datasets"))?;
    datasets.extend(items.into_iter().map(|item| dataset(item, vec![])));
    Ok(())
}
