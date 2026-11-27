use hdf5_reader::{Dataset, Datatype, Hdf5File as File, StringSize};
use std::io;

pub fn error(message: impl Into<String>) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, message.into())
}

pub type Result<T> = std::result::Result<T, Box<dyn std::error::Error>>;

pub fn compound(dataset: &Dataset, field: &str) -> Result<(usize, usize, usize)> {
    let Datatype::Compound { fields, .. } = dataset.dtype() else {
        return Err(error("expected compound dataset").into());
    };
    let value = fields
        .iter()
        .find(|part| part.name == field)
        .ok_or_else(|| error(format!("missing compound member {field}")))?;
    let raw_size = dataset.raw_element_size()?;
    let offset = value.byte_offset as usize;
    let width = match value.datatype {
        Datatype::FixedPoint { size, .. } => usize::from(size),
        Datatype::String {
            size: StringSize::Fixed(size),
            ..
        } => size as usize,
        _ => return Err(error(format!("unsupported compound member type for {field}")).into()),
    };
    if offset.checked_add(width).is_none_or(|end| end > raw_size) {
        return Err(error(format!("invalid bounds for compound member {field}")).into());
    }
    Ok((raw_size, offset, width))
}

pub fn trim_field(bytes: &[u8]) -> Result<&str> {
    Ok(std::str::from_utf8(bytes)?.trim_matches([' ', '\0']))
}

pub fn connection_ids(file: &File) -> Result<Vec<(String, u32)>> {
    let data = file.dataset("/Geometry/GeomPreprocess/Node Info/Node Attributes")?;
    let (size, name_at, name_width) = compound(&data, "Name")?;
    let (_, kind_at, kind_width) = compound(&data, "Type")?;
    let raw = data.read_raw_bytes()?;
    let mut ids = Vec::new();
    for (index, row) in raw.chunks_exact(size).enumerate() {
        let node_type = trim_field(&row[kind_at..kind_at + kind_width])?;
        if node_type == "SA 2D Conn" {
            let name = trim_field(&row[name_at..name_at + name_width])?;
            ids.push((name.to_owned(), u32::try_from(index + 1)?));
        }
    }
    Ok(ids)
}

pub fn cell_count(file: &File, area: &str) -> Result<usize> {
    let dataset = file.dataset("/Geometry/2D Flow Areas/Attributes")?;
    let (size, name_at, name_width) = compound(&dataset, "Name")?;
    let (_, count_at, count_width) = compound(&dataset, "Cell Count")?;
    if count_width != 4 {
        return Err(error("expected four-byte Cell Count").into());
    }
    let bytes = dataset.read_raw_bytes()?;
    let mut matching = bytes
        .chunks_exact(size)
        .filter(|row| trim_field(&row[name_at..name_at + name_width]).ok() == Some(area))
        .map(|row| u32::from_le_bytes(row[count_at..count_at + 4].try_into().unwrap()));
    match (matching.next(), matching.next()) {
        (Some(n), None) if n != 0 => Ok(n as usize),
        _ => Err(error(format!(
            "missing or ambiguous physical cell count for {area}"
        ))
        .into()),
    }
}
