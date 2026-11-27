//! Source paths and provenance for explicit plan selection.

use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::{
    ffi::OsString,
    fs::{self, File},
    io::{self, Read},
    path::{Component, Path, PathBuf},
};

type Result<T> = std::result::Result<T, Box<dyn std::error::Error>>;

fn invalid(message: impl Into<String>) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, message.into())
}

#[derive(Debug)]
pub struct ProjectSources {
    pub project: PathBuf,
    pub plan: PathBuf,
    pub geometry: PathBuf,
    pub geometry_hdf: PathBuf,
    pub unsteady: PathBuf,
    pub unsteady_hdf: Option<PathBuf>,
    pub sediment: Option<PathBuf>,
    pub mapper: Option<PathBuf>,
    pub projection: Option<PathBuf>,
    pub gridded_dss: Option<PathBuf>,
    pub plan_number: String,
    pub geometry_number: String,
    pub english: bool,
    pub sediment_active: bool,
}

fn records<'a>(text: &'a str, key: &'a str) -> impl Iterator<Item = &'a str> {
    text.lines()
        .filter_map(|line| line.split_once('='))
        .filter_map(move |(name, value)| (name.trim() == key).then_some(value.trim()))
        .filter(|value| !value.is_empty())
}

fn single<'a>(text: &'a str, key: &'a str) -> Result<Option<&'a str>> {
    let mut values = records(text, key);
    let first = values.next();
    if values.next().is_some() {
        return Err(invalid(format!("multiple {key} records")).into());
    }
    Ok(first)
}

fn reference(token: &str, role: u8) -> Result<&str> {
    let bytes = token.as_bytes();
    if bytes.len() != 3 || bytes[0] != role || !bytes[1..].iter().all(u8::is_ascii_digit) {
        return Err(invalid(format!("invalid {} reference {token:?}", role as char)).into());
    }
    Ok(&token[1..])
}

fn exact_child(parent: &Path, name: &str) -> Result<Option<PathBuf>> {
    let mut match_path = None;
    for entry in fs::read_dir(parent)? {
        let entry = entry?;
        let actual = entry.file_name();
        if let Some(actual) = actual.to_str()
            && actual.eq_ignore_ascii_case(name)
        {
            if actual != name || match_path.is_some() {
                return Err(invalid(format!(
                    "ambiguous or mismatched case: {} / {name}",
                    parent.display()
                ))
                .into());
            }
            if entry.file_type()?.is_symlink() {
                return Err(
                    invalid(format!("symlink dependency: {}", entry.path().display())).into(),
                );
            }
            match_path = Some(entry.path());
        }
    }
    Ok(match_path)
}

fn require_file(path: Option<PathBuf>, label: &str) -> Result<PathBuf> {
    path.filter(|path| path.is_file())
        .ok_or_else(|| invalid(format!("missing file {label}")).into())
}

fn local_reference(root: &Path, raw: &str) -> Result<PathBuf> {
    let portable = raw.replace('\\', "/");
    let mut current = root.to_owned();
    for part in Path::new(&portable).components() {
        match part {
            Component::CurDir => {}
            Component::Normal(name) => {
                let name = name
                    .to_str()
                    .ok_or_else(|| invalid("non-UTF8 dependency"))?;
                if name.contains(':') {
                    return Err(invalid(format!("nonlocal dependency: {raw}")).into());
                }
                current = exact_child(&current, name)?
                    .ok_or_else(|| invalid(format!("missing dependency {raw}")))?;
            }
            _ => return Err(invalid(format!("nonlocal dependency: {raw}")).into()),
        }
    }
    require_file(Some(current), raw)
}

fn mapper_projection(mapper: &Path, root: &Path) -> Result<Option<PathBuf>> {
    let xml = fs::read_to_string(mapper)?;
    let doc = roxmltree::Document::parse(&xml)?;
    let node = doc
        .descendants()
        .find(|node| node.has_tag_name("RASProjectionFilename"));
    node.and_then(|node| node.attribute("Filename"))
        .filter(|filename| !filename.trim().is_empty())
        .map(|filename| local_reference(root, filename))
        .transpose()
}

pub fn resolve(project: &Path, requested: &str) -> Result<ProjectSources> {
    let plan_id = if requested.len() == 2 {
        format!("p{requested}")
    } else {
        requested.to_owned()
    };
    let plan_number = reference(&plan_id, b'p')?.to_owned();
    let root = project
        .parent()
        .filter(|path| !path.as_os_str().is_empty())
        .unwrap_or_else(|| Path::new("."));
    let file_name = project
        .file_name()
        .and_then(|name| name.to_str())
        .ok_or_else(|| invalid("missing project filename"))?;
    let base = file_name
        .strip_suffix(".prj")
        .ok_or_else(|| invalid("expected a .prj file"))?;
    let project = require_file(exact_child(root, file_name)?, file_name)?;
    let prj = fs::read_to_string(&project)?;
    let is_english = prj.lines().any(|line| line.trim() == "English Units");
    let is_si = prj.lines().any(|line| line.trim() == "SI Units");
    if is_english == is_si {
        return Err(invalid("project requires one hydraulic unit system").into());
    }
    if !records(&prj, "Plan File").any(|id| id == plan_id) {
        return Err(invalid(format!("{plan_id} is not declared by the project")).into());
    }
    let optional = |extension: &str| exact_child(root, &format!("{base}.{extension}"));
    let required = |extension: &str| require_file(optional(extension)?, extension);
    let plan = required(&plan_id)?;
    let plan_text = fs::read_to_string(&plan)?;
    let geometry_id =
        single(&plan_text, "Geom File")?.ok_or_else(|| invalid("missing Geom File"))?;
    let unsteady_id =
        single(&plan_text, "Flow File")?.ok_or_else(|| invalid("missing Flow File"))?;
    let geometry_number = reference(geometry_id, b'g')?.to_owned();
    reference(unsteady_id, b'u')?;
    let geometry = required(geometry_id)?;
    let geometry_hdf = required(&format!("{geometry_id}.hdf"))?;
    let unsteady = required(unsteady_id)?;
    let unsteady_hdf = optional(&format!("{unsteady_id}.hdf"))?;
    let sediment_active = single(&plan_text, "Run Sediment")?.is_some_and(|value| value != "0");
    let sediment = single(&plan_text, "Sediment File")?
        .map(|id| {
            reference(id, b's')?;
            required(id)
        })
        .transpose()?;
    if sediment_active && sediment.is_none() {
        return Err(invalid("active sediment requires a Sediment File").into());
    }
    let mapper = optional("rasmap")?;
    let projection = if let Some(mapper) = &mapper {
        mapper_projection(mapper, root)?
    } else {
        optional("projection.prj")?
    };

    let flow = fs::read_to_string(&unsteady)?;
    let precipitation_mode = single(&flow, "Precipitation Mode")?;
    let is_gridded = precipitation_mode == Some("Enable")
        && records(&flow, "Met BC").any(|v| v == "Precipitation|Mode=Gridded");
    let gridded_dss = if is_gridded
        && records(&flow, "Met BC").any(|v| v == "Precipitation|Gridded Source=DSS")
    {
        let mut paths = records(&flow, "Met BC")
            .filter_map(|v| v.strip_prefix("Precipitation|Gridded DSS Filename="));
        let raw = paths
            .next()
            .filter(|name| !name.trim().is_empty())
            .ok_or_else(|| invalid("missing Gridded DSS Filename"))?;
        if paths.next().is_some() {
            return Err(invalid("multiple Gridded DSS Filename records").into());
        }
        Some(local_reference(root, raw.trim())?)
    } else {
        None
    };
    Ok(ProjectSources {
        project,
        plan,
        geometry,
        geometry_hdf,
        unsteady,
        unsteady_hdf,
        sediment,
        mapper,
        projection,
        gridded_dss,
        plan_number,
        geometry_number,
        english: is_english,
        sediment_active,
    })
}

pub fn assessment(path: &Path) -> Result<Value> {
    let mut file = File::open(path)?;
    let bytes = file.metadata()?.len();
    let mut sha = Sha256::new();
    let mut buffer = vec![0; 1024 * 1024];
    loop {
        let count = file.read(&mut buffer)?;
        if count == 0 {
            break;
        }
        sha.update(&buffer[..count]);
    }
    Ok(json!({"path": path, "bytes": bytes, "sha256": format!("{:x}", sha.finalize())}))
}

impl ProjectSources {
    pub fn manifest(&self) -> Result<Value> {
        let roles = [
            ("project", Some(&self.project)),
            ("plan", Some(&self.plan)),
            ("geometry", Some(&self.geometry)),
            ("geometry_hdf", Some(&self.geometry_hdf)),
            ("unsteady", Some(&self.unsteady)),
            ("unsteady_hdf", self.unsteady_hdf.as_ref()),
            ("sediment", self.sediment.as_ref()),
            ("mapper", self.mapper.as_ref()),
            ("projection", self.projection.as_ref()),
            ("precipitation_dss", self.gridded_dss.as_ref()),
        ];
        let inputs = roles
            .into_iter()
            .filter_map(|(role, path)| path.map(|path| (role, path)))
            .map(|(role, path)| Ok((role.to_owned(), assessment(path)?)))
            .collect::<Result<serde_json::Map<_, _>>>()?;
        let wkt = self
            .projection
            .as_ref()
            .map(fs::read_to_string)
            .transpose()?;
        Ok(json!({
            "version": 1,
            "plan_number": self.plan_number,
            "geometry_number": self.geometry_number,
            "hydraulic_units": if self.english { "US Customary" } else { "SI" },
            "projection_wkt": wkt,
            "vertical_datum": null,
            "sediment_active": self.sediment_active,
            "inputs": inputs,
        }))
    }

    pub fn solver_names(&self) -> Result<[OsString; 3]> {
        let base = self
            .project
            .file_stem()
            .and_then(|name| name.to_str())
            .ok_or_else(|| invalid("invalid project name"))?;
        Ok([
            format!("{base}.p{}.tmp.hdf", self.plan_number).into(),
            format!("{base}.b{}", self.plan_number).into(),
            format!("{base}.x{}", self.geometry_number).into(),
        ])
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn ignores_dormant_grid_file_but_does_not_allow_escaping_reference() {
        let work = tempfile::tempdir().unwrap();
        let root = work.path();
        let project = root.join("Test.prj");
        fs::write(
            &project,
            "Proj Title=Fixture\nEnglish Units\nPlan File=p02\n",
        )
        .unwrap();
        fs::write(root.join("Test.p02"), "Geom File=g09\nFlow File=u03\n").unwrap();
        fs::write(root.join("Test.g09"), "").unwrap();
        fs::write(root.join("Test.g09.hdf"), "").unwrap();
        let flow = root.join("Test.u03");
        let metadata = "Met BC=Precipitation|Mode=Gridded\nMet BC=Precipitation|Gridded Source=DSS\nMet BC=Precipitation|Gridded DSS Filename=../sample.dss\n";
        fs::write(&flow, format!("Precipitation Mode=Disable\n{metadata}")).unwrap();
        let sources = resolve(&project, "02").unwrap();
        assert!(sources.gridded_dss.is_none());
        assert_eq!(sources.solver_names().unwrap()[2], "Test.x09");
        fs::write(&flow, format!("Precipitation Mode=Enable\n{metadata}")).unwrap();
        assert!(
            resolve(&project, "02")
                .unwrap_err()
                .to_string()
                .contains("nonlocal dependency")
        );
    }
}
