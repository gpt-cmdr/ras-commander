use serde::{Deserialize, Serialize};
use std::{
    collections::HashSet,
    error::Error,
    fs::{self, OpenOptions},
    io::Write,
    path::{Path, PathBuf},
};

mod export;
mod h5write;
use h5write::{Attr, Dataset, File, H5Type, Storage, Values};

type Result<T> = std::result::Result<T, Box<dyn Error>>;

#[derive(Deserialize, Serialize)]
struct Field {
    name: String,
    shape: Option<Vec<u64>>,
    dtype_hex: String,
    size: u32,
    data: PathBuf,
}

#[derive(Deserialize, Serialize)]
struct Group {
    name: String,
    attrs: Vec<Field>,
}

#[derive(Deserialize, Serialize)]
struct Array {
    #[serde(flatten)]
    field: Field,
    attrs: Vec<Field>,
    chunks: Option<Vec<u64>>,
    max_shape: Option<Vec<u64>>,
    deflate: Option<u32>,
    #[serde(default)]
    shuffle: bool,
    fill: Option<PathBuf>,
}

#[derive(Deserialize, Serialize)]
struct Schema {
    groups: Vec<Group>,
    datasets: Vec<Array>,
    #[serde(default)]
    hard_links: Vec<(String, String)>,
}

fn path_name(name: &str) -> Result<String> {
    let path = name.strip_prefix('/').unwrap_or(name);
    if !path.is_empty()
        && path
            .split('/')
            .any(|part| part.is_empty() || part == "." || part == ".." || part.contains('\0'))
    {
        return Err(format!("invalid HDF object name: {name}").into());
    }
    Ok(path.to_owned())
}

fn local_read(root: &Path, relative: &Path) -> Result<Vec<u8>> {
    if relative
        .components()
        .any(|part| !matches!(part, std::path::Component::Normal(_)))
    {
        return Err(format!("expected a relative payload path: {}", relative.display()).into());
    }
    let path = root.join(relative).canonicalize()?;
    if !path.starts_with(root) {
        return Err(format!("payload escapes schema directory: {}", relative.display()).into());
    }
    Ok(fs::read(path)?)
}

fn materialize(root: &Path, field: &Field) -> Result<(H5Type, Vec<u8>)> {
    let raw = field.dtype_hex.as_bytes();
    if raw.len() < 20 || !raw.len().is_multiple_of(2) || !raw.iter().all(u8::is_ascii_hexdigit) {
        return Err(format!("invalid datatype encoding for {}", field.name).into());
    }
    let bytes: Vec<u8> = raw
        .as_chunks::<2>()
        .0
        .iter()
        .map(|pair| u8::from_str_radix(std::str::from_utf8(pair).unwrap(), 16))
        .collect::<std::result::Result<_, _>>()?;
    if bytes[..2] != [3, 0]
        || u32::from_le_bytes(bytes[6..10].try_into()?) != field.size
        || field.size == 0
    {
        return Err(format!("datatype encoding or width mismatch for {}", field.name).into());
    }
    let kind = bytes[2] & 0xf;
    if !matches!(kind, 0..=4 | 6 | 8 | 10) {
        return Err(format!("unsupported datatype class {kind} for {}", field.name).into());
    }
    let shape = field.shape.as_deref().unwrap_or_default();
    if shape.len() > 32 {
        return Err(format!("too many dimensions for {}", field.name).into());
    }
    let expected = shape
        .iter()
        .try_fold(u64::from(field.size), |n, dim| n.checked_mul(*dim))
        .ok_or_else(|| format!("oversized payload for {}", field.name))?;
    let data = local_read(root, &field.data)?;
    if data.len() as u64 != expected {
        return Err(format!(
            "expected {expected} bytes for {}, found {}",
            field.name,
            data.len()
        )
        .into());
    }
    Ok((
        H5Type::Encoded {
            message: bytes[2..].to_vec(),
            width: field.size,
        },
        data,
    ))
}

fn attributes(root: &Path, fields: Vec<Field>) -> Result<Vec<Attr>> {
    fields
        .into_iter()
        .map(|field| {
            if field.name.is_empty() || field.name.contains('\0') {
                return Err("empty or NUL-containing attribute name".into());
            }
            let (dtype, bytes) = materialize(root, &field)?;
            Ok(Attr {
                name: field.name,
                dtype,
                shape: field.shape,
                values: Values::Bytes(bytes),
            })
        })
        .collect()
}

fn compile(schema_path: &Path) -> Result<Vec<u8>> {
    let schema_path = schema_path.canonicalize()?;
    let root = schema_path.parent().ok_or("schema path has no parent")?;
    let schema: Schema = serde_json::from_slice(&fs::read(&schema_path)?)?;
    let mut file = File::default();
    let mut seen = HashSet::new();
    for group in schema.groups {
        let name = path_name(&group.name)?;
        if !seen.insert(name.clone()) {
            return Err(format!("duplicate group {}", group.name).into());
        }
        let attrs = attributes(root, group.attrs)?;
        if name.is_empty() {
            file.attrs = attrs;
        } else {
            file.group_attrs.push((name, attrs));
        }
    }
    for array in schema.datasets {
        let field = array.field;
        let name = path_name(&field.name)?;
        if name.is_empty() || !seen.insert(name.clone()) {
            return Err(format!("invalid or duplicate dataset {}", field.name).into());
        }
        let (dtype, data) = materialize(root, &field)?;
        let shape = field.shape.as_deref().unwrap_or_default();
        if array.chunks.as_ref().is_some_and(|chunks| {
            chunks.len() != shape.len()
                || shape.is_empty()
                || chunks.iter().any(|&n| n == 0 || n > u32::MAX.into())
        }) || array.max_shape.as_ref().is_some_and(|max| {
            max.len() != shape.len() || max.iter().zip(shape).any(|(m, n)| m < n)
        }) || array
            .deflate
            .is_some_and(|level| level > 9 || array.chunks.is_none())
            || (array.shuffle && array.deflate.is_none())
        {
            return Err(format!("invalid or unsupported storage layout for {name}").into());
        }
        let fill = match array.fill {
            Some(ref relative) => local_read(root, relative)?,
            None => vec![0; field.size as usize],
        };
        if fill.len() != field.size as usize {
            return Err(format!("invalid fill width for {name}").into());
        }
        file.datasets.push(Dataset {
            name,
            dtype,
            data,
            fill,
            fill_is_explicit: array.fill.is_some(),
            shape: field.shape,
            max_shape: array.max_shape,
            storage: Storage {
                chunks: array.chunks,
                deflate: array.deflate,
                shuffle: array.shuffle,
            },
            attrs: attributes(root, array.attrs)?,
        });
    }
    let mut aliases = HashSet::new();
    for (alias, target) in schema.hard_links {
        let alias = path_name(&alias)?;
        let target = path_name(&target)?;
        let parent = alias.rsplit_once('/').map_or("", |(parent, _)| parent);
        if alias.is_empty()
            || target.is_empty()
            || seen.contains(&alias)
            || !seen.contains(&target)
            || !aliases.insert(alias.clone())
            || (!parent.is_empty() && !file.group_attrs.iter().any(|(name, _)| name == parent))
        {
            return Err(format!("invalid HDF hard link {alias} -> {target}").into());
        }
        file.hard_links.push((alias, target));
    }
    Ok(h5write::encode(&file))
}

fn main() -> Result<()> {
    let mut args = std::env::args_os().skip(1).map(PathBuf::from);
    let schema = args
        .next()
        .ok_or("usage: ras-plan-hdf-writer SCHEMA OUTPUT")?;
    let output = args
        .next()
        .ok_or("usage: ras-plan-hdf-writer SCHEMA OUTPUT")?;
    if schema == Path::new("export") {
        let destination = args
            .next()
            .ok_or("usage: ras-plan-hdf-writer export INPUT NEW_SCHEMA_DIR")?;
        if args.next().is_some() {
            return Err("usage: ras-plan-hdf-writer export INPUT NEW_SCHEMA_DIR".into());
        }
        return export::export(&output, &destination);
    }
    if args.next().is_some() {
        return Err("usage: ras-plan-hdf-writer SCHEMA OUTPUT".into());
    }
    let bytes = compile(&schema)?;
    let mut destination = OpenOptions::new()
        .create_new(true)
        .write(true)
        .open(output)?;
    destination.write_all(&bytes)?;
    destination.sync_all()?;
    Ok(())
}
