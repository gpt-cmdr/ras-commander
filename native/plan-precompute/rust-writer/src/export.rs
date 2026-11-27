use hdf5_reader::{
    Dataset, Datatype, Hdf5File as File, RawAttribute,
    group::Group,
    messages::{HdfMessage, dataspace::DataspaceType},
    object_header::ObjectHeader,
};
use std::{
    collections::HashMap,
    fs,
    path::{Path, PathBuf},
};

use crate::{Array, Field, Group as SchemaGroup, Result, Schema};

struct Export<'a> {
    file: &'a File,
    root: &'a Path,
    schema: Schema,
    addresses: HashMap<u64, String>,
    payload_count: usize,
}

impl Export<'_> {
    fn payload(&mut self, data: &[u8]) -> Result<PathBuf> {
        self.payload_count += 1;
        let name = PathBuf::from(format!("payload-{:04}.bin", self.payload_count));
        fs::write(self.root.join(&name), data)?;
        Ok(name)
    }

    fn field(
        &mut self,
        name: String,
        datatype: &[u8],
        shape: Option<Vec<u64>>,
        bytes: &[u8],
    ) -> Result<Field> {
        let size = u32::from_le_bytes(datatype.get(4..8).ok_or("short datatype")?.try_into()?);
        let mut dtype_hex = String::with_capacity(4 + 2 * datatype.len());
        dtype_hex.push_str("0300");
        for byte in datatype {
            use std::fmt::Write;
            write!(dtype_hex, "{byte:02x}")?;
        }
        Ok(Field {
            name,
            shape,
            dtype_hex,
            size,
            data: self.payload(bytes)?,
        })
    }

    fn attributes(&mut self, attrs: Vec<RawAttribute>) -> Result<Vec<Field>> {
        attrs
            .into_iter()
            .map(|item| {
                let (msg, datatype) = item.into_parts();
                validate_fixed_type(&msg.datatype)?;
                if msg.dataspace.dataspace_type == DataspaceType::Null {
                    return Err(format!("null attribute dataspace: {}", msg.name).into());
                }
                let shape = (msg.dataspace.dataspace_type == DataspaceType::Simple)
                    .then_some(msg.dataspace.dims);
                let count = shape.as_deref().unwrap_or_default().iter().product::<u64>() as usize;
                let size =
                    u32::from_le_bytes(datatype.get(4..8).ok_or("short datatype")?.try_into()?)
                        as usize;
                let expected = count.checked_mul(size).ok_or("oversized attribute")?;
                let bytes = msg
                    .raw_data
                    .get(..expected)
                    .ok_or("short attribute payload")?;
                self.field(msg.name, &datatype, shape, bytes)
            })
            .collect()
    }

    fn visit_group(&mut self, path: &str, group: Group) -> Result<()> {
        if !self.record_address(path, group.address()) {
            return Ok(());
        }
        let attrs = self.attributes(group.raw_attributes()?)?;
        self.schema.groups.push(SchemaGroup {
            name: path.to_owned(),
            attrs,
        });
        let (groups, datasets) = group.members()?;
        let parent = path.trim_end_matches('/');
        for child in groups {
            self.visit_group(&format!("{parent}/{}", child.name()), child)?;
        }
        for dataset in datasets {
            self.visit_dataset(&format!("{parent}/{}", dataset.name()), dataset)?;
        }
        Ok(())
    }

    fn record_address(&mut self, path: &str, address: u64) -> bool {
        if let Some(target) = self.addresses.get(&address) {
            self.schema
                .hard_links
                .push((path.to_owned(), target.clone()));
            return false;
        }
        self.addresses.insert(address, path.to_owned());
        true
    }

    fn visit_dataset(&mut self, name: &str, dataset: Dataset) -> Result<()> {
        if !self.record_address(name, dataset.address()) {
            return Ok(());
        }
        validate_fixed_type(dataset.dtype())?;
        let sb = self.file.superblock();
        let header = ObjectHeader::parse_at_storage(
            self.file.storage(),
            dataset.address(),
            sb.offset_size,
            sb.length_size,
        )?;
        let mut deflate = None;
        let mut shuffle = false;
        for message in header.messages {
            match message {
                HdfMessage::FilterPipeline(pipeline) => {
                    for filter in pipeline.filters {
                        match (filter.id, filter.client_data.as_slice()) {
                            (2, [_]) if !shuffle && deflate.is_none() => shuffle = true,
                            (1, [level]) if deflate.is_none() => deflate = Some(*level),
                            _ => {
                                return Err(
                                    format!("unsupported filter pipeline for {name}").into()
                                );
                            }
                        }
                    }
                }
                HdfMessage::Dataspace(space) if space.dataspace_type == DataspaceType::Null => {
                    return Err(format!("null dataset dataspace: {name}").into());
                }
                HdfMessage::ExternalFiles(_) => {
                    return Err(format!("external dataset storage: {name}").into());
                }
                _ => {}
            }
        }
        let attrs = self.attributes(dataset.raw_attributes()?)?;
        let shape = (!dataset.shape().is_empty()).then(|| dataset.shape().to_vec());
        let field = self.field(
            name.to_owned(),
            &dataset.raw_datatype()?,
            shape,
            &dataset.read_raw_bytes()?,
        )?;
        let chunks = dataset
            .chunks()
            .map(|dims| dims.into_iter().map(u64::from).collect());
        let max_shape = chunks.as_ref().map(|_| {
            dataset
                .max_dims()
                .unwrap_or_else(|| dataset.shape())
                .to_vec()
        });
        let fill = dataset
            .fill_value()
            .and_then(|v| v.value.as_ref())
            .map(|v| self.payload(v))
            .transpose()?;
        self.schema.datasets.push(Array {
            field,
            attrs,
            chunks,
            max_shape,
            deflate,
            shuffle,
            fill,
        });
        Ok(())
    }
}

fn validate_fixed_type(datatype: &Datatype) -> Result<()> {
    match datatype {
        Datatype::Reference { .. } | Datatype::VarLen { .. } => {
            return Err("references and variable-length HDF types require relocation".into());
        }
        Datatype::Compound { fields, .. } => {
            for field in fields {
                validate_fixed_type(&field.datatype)?;
            }
        }
        Datatype::Array { base, .. } | Datatype::Enum { base, .. } => validate_fixed_type(base)?,
        _ => {}
    }
    Ok(())
}

pub fn export(file: &Path, root: &Path) -> Result<()> {
    let file = File::open(file)?;
    fs::create_dir(root)?;
    let schema = Schema {
        groups: Vec::new(),
        datasets: Vec::new(),
        hard_links: Vec::new(),
    };
    let mut exporter = Export {
        file: &file,
        root,
        schema,
        addresses: HashMap::new(),
        payload_count: 0,
    };
    exporter.visit_group("/", file.root_group()?)?;
    fs::write(
        root.join("schema.json"),
        serde_json::to_vec_pretty(&exporter.schema)?,
    )?;
    Ok(())
}
