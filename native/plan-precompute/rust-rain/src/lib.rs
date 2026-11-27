//! Read source DSS6 precipitation intervals in plan order without invoking HEC-RAS.
//! Event row construction and spatial interpolation belong to the plan compiler.

use chrono::{NaiveDate, NaiveDateTime, NaiveTime};
use dss_core::Grid;
use dss_core::dss6::{Dss6File, FileSource, source::byte_offset_word};
use serde::Serialize;
use std::{
    error::Error,
    fs, io,
    path::{Component, Path, PathBuf},
    time::SystemTime,
};

pub type RainResult<T> = Result<T, Box<dyn Error + Send + Sync>>;

fn invalid(message: impl Into<String>) -> Box<dyn Error + Send + Sync> {
    io::Error::new(io::ErrorKind::InvalidData, message.into()).into()
}

fn parse_date_time(date: &str, time: &str) -> RainResult<NaiveDateTime> {
    let date = NaiveDate::parse_from_str(date, "%d%b%Y")?;
    if time == "2400" {
        let next_day = date
            .succ_opt()
            .ok_or_else(|| invalid("24:00 date overflow"))?;
        return Ok(next_day.and_time(NaiveTime::MIN));
    }
    if time.len() != 4 || !time.bytes().all(|digit| digit.is_ascii_digit()) {
        return Err(invalid(format!("Invalid HEC time {time:?}")));
    }
    Ok(date.and_time(NaiveTime::parse_from_str(time, "%H%M")?))
}

#[derive(Debug, Clone, Copy, Serialize)]
pub struct SimulationWindow {
    start: NaiveDateTime,
    end: NaiveDateTime,
}

impl SimulationWindow {
    pub fn new(start: NaiveDateTime, end: NaiveDateTime) -> RainResult<Self> {
        if start >= end {
            return Err(invalid("Simulation start must precede the end"));
        }
        Ok(Self { start, end })
    }

    pub fn parse(plan: &str) -> RainResult<Self> {
        let values: Vec<_> = required_setting(plan, "Simulation Date")?
            .split(',')
            .map(str::trim)
            .collect();
        let [start_date, start_time, end_date, end_time] = values.as_slice() else {
            return Err(invalid(
                "Simulation Date requires start and end date/time pairs",
            ));
        };
        Self::new(
            parse_date_time(start_date, start_time)?,
            parse_date_time(end_date, end_time)?,
        )
    }

    pub fn start(&self) -> NaiveDateTime {
        self.start
    }

    pub fn end(&self) -> NaiveDateTime {
        self.end
    }
}

fn pathname_parts(pathname: &str) -> Option<[&str; 6]> {
    let body = pathname.strip_prefix('/')?.strip_suffix('/')?;
    let parts: Vec<_> = body.split('/').collect();
    parts.try_into().ok()
}

fn pathname_date(value: &str) -> RainResult<NaiveDateTime> {
    let (date, time) = value
        .split_once(':')
        .ok_or_else(|| invalid(format!("DSS pathname interval lacks a time: {value:?}")))?;
    parse_date_time(date, time)
}

#[derive(Debug, Clone, Serialize)]
pub struct RainSource {
    pub authored_filename: String,
    pub representative_pathname: String,
    /// DSS pathname identity in A, B, C and F order.
    pub family: [String; 4],
    pub ratio: Option<f32>,
}

impl RainSource {
    pub fn parse(flow: &str) -> RainResult<Self> {
        for (key, wanted) in [
            ("Precipitation Mode", "Enable"),
            ("Met BC=Precipitation|Mode", "Gridded"),
            ("Met BC=Precipitation|Gridded Source", "DSS"),
        ] {
            if !required_setting(flow, key)?.eq_ignore_ascii_case(wanted) {
                return Err(invalid(format!("Expected {key}={wanted}")));
            }
        }
        let filename = required_setting(flow, "Met BC=Precipitation|Gridded DSS Filename")?;
        let representative = required_setting(flow, "Met BC=Precipitation|Gridded DSS Pathname")?;
        let [a, b, c, d, e, f] = pathname_parts(representative)
            .ok_or_else(|| invalid("DSS pathname must contain six parts"))?;
        if !representative.is_ascii()
            || [a, b, c, f].iter().any(|part| part.is_empty())
            || pathname_date(d)? >= pathname_date(e)?
        {
            return Err(invalid("Invalid DSS precipitation family selector"));
        }
        let ratio = setting(flow, "Met BC=Precipitation|Ratio")?
            .map(str::parse::<f32>)
            .transpose()?;
        if ratio.is_some_and(|value| !value.is_finite() || value <= 0.0) {
            return Err(invalid("Invalid precipitation ratio"));
        }
        Ok(Self {
            authored_filename: filename.to_owned(),
            representative_pathname: representative.to_owned(),
            family: [a, b, c, f].map(str::to_owned),
            ratio,
        })
    }

    /// Resolve a project-relative source using the path spelling in the flow file.
    /// Callers with an alternate approved input root can pass a resolved path to open.
    pub fn resolve(&self, project: &Path) -> RainResult<PathBuf> {
        let normalized = self.authored_filename.replace('\\', "/");
        let path = Path::new(&normalized);
        if normalized.contains(':')
            || path
                .components()
                .any(|part| !matches!(part, Component::Normal(_) | Component::CurDir))
        {
            return Err(invalid(
                "The DSS file must be project-relative for automatic resolution",
            ));
        }
        Ok(project.join(path))
    }
}

fn required_setting<'a>(text: &'a str, key: &str) -> RainResult<&'a str> {
    setting(text, key)?.ok_or_else(|| invalid(format!("Missing {key}")))
}

fn setting<'a>(text: &'a str, key: &str) -> RainResult<Option<&'a str>> {
    // Met BC uses a nested equals sign. Matching the full prefix preserves it.
    let mut matches = text
        .lines()
        .map(str::trim_start)
        .filter_map(|line| line.strip_prefix(key)?.trim_start().strip_prefix('='))
        .map(str::trim);
    let value = matches.next();
    if matches.next().is_some() {
        return Err(invalid(format!("Duplicate {key}")));
    }
    if value == Some("") {
        return Err(invalid(format!("Empty {key}")));
    }
    Ok(value)
}
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct RainInterval {
    pub pathname: String,
    pub start: NaiveDateTime,
    pub end: NaiveDateTime,
}

#[derive(Debug)]
struct IndexedInterval {
    interval: RainInterval,
    /// HEC-DSS6 info-block word address, not a physical byte offset.
    info_word: i64,
    record_type: i32,
}

fn validate_coverage(
    window: SimulationWindow,
    intervals: &mut [IndexedInterval],
) -> RainResult<()> {
    intervals.sort_by_key(|record| record.interval.start);
    let mut expected = window.start;
    for record in intervals {
        let interval = &record.interval;
        if interval.start != expected {
            return Err(invalid(format!(
                "DSS intervals overlap or leave a gap at {expected}: {}",
                interval.pathname
            )));
        }
        if interval.end > window.end {
            return Err(invalid(format!(
                "DSS interval extends past the simulation window: {}",
                interval.pathname
            )));
        }
        expected = interval.end;
    }
    if expected != window.end {
        return Err(invalid(format!(
            "DSS coverage ends at {expected}, expected {}",
            window.end
        )));
    }
    Ok(())
}

fn select_neighbors(
    mut candidates: Vec<IndexedInterval>,
    mut expected: NaiveDateTime,
    count: usize,
    before: bool,
) -> RainResult<Vec<IndexedInterval>> {
    let boundary = |record: &IndexedInterval| {
        if before {
            record.interval.end
        } else {
            record.interval.start
        }
    };
    candidates.sort_by_key(boundary);
    if before {
        candidates.reverse();
    }
    let mut candidates = candidates.into_iter().peekable();
    let mut selected = Vec::new();
    for _ in 0..count {
        let record = candidates
            .next()
            .filter(|record| boundary(record) == expected)
            .ok_or_else(|| invalid(format!("Missing contiguous DSS neighbor at {expected}")))?;
        if candidates
            .peek()
            .is_some_and(|record| boundary(record) == expected)
        {
            return Err(invalid(format!("Duplicate DSS neighbors at {expected}")));
        }
        expected = if before {
            record.interval.start
        } else {
            record.interval.end
        };
        selected.push(record);
    }
    if before {
        selected.reverse();
    }
    Ok(selected)
}
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct AlbersMetadata {
    pub datum: i32,
    pub units: String,
    pub first_standard_parallel: f32,
    pub second_standard_parallel: f32,
    pub central_meridian: f32,
    pub latitude_of_projection_origin: f32,
    pub false_easting: f32,
    pub false_northing: f32,
}

#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct GridLayout {
    pub source_units: String,
    pub data_type: i32,
    pub nx: usize,
    pub ny: usize,
    pub cell_size: f32,
    pub lower_left_cell: [i32; 2],
    pub cell_zero_origin: [f32; 2],
    pub srs_name: String,
    pub srs_definition_type: i32,
    pub srs_definition: String,
    pub albers: Option<AlbersMetadata>,
    pub time_zone_id: String,
    pub time_zone_raw_offset: i32,
    pub null_value_f32_bits: u32,
    pub interval_seconds: i64,
}

impl GridLayout {
    fn from_grid(grid: &Grid, interval: &RainInterval) -> RainResult<Self> {
        let invalid_record = |reason| invalid(format!("{reason}: {}", interval.pathname));
        if !grid.is_interval || !grid.is_time_stamped || grid.data_type != 1 {
            return Err(invalid_record("Expected period-cumulative precipitation"));
        }
        let epoch = NaiveDate::from_ymd_opt(1899, 12, 31)
            .unwrap()
            .and_time(NaiveTime::MIN);
        if grid.start_time != Some((interval.start - epoch).num_seconds())
            || grid.end_time != Some((interval.end - epoch).num_seconds())
        {
            return Err(invalid_record(
                "Grid header times disagree with the DSS pathname",
            ));
        }
        if grid.data_units.is_empty() || grid.srs_definition.is_empty() {
            return Err(invalid_record("Grid lacks units or coordinate reference"));
        }
        if grid.nx == 0
            || grid.ny == 0
            || !grid.cell_size.is_finite()
            || grid.cell_size <= 0.0
            || !grid.extent().iter().all(|v| v.is_finite())
            || grid.nx.checked_mul(grid.ny) != Some(grid.data.len())
        {
            return Err(invalid_record("Invalid grid shape, dimensions or extent"));
        }
        Ok(Self {
            source_units: grid.data_units.clone(),
            data_type: grid.data_type,
            nx: grid.nx,
            ny: grid.ny,
            cell_size: grid.cell_size,
            lower_left_cell: [grid.lower_left_cell_x, grid.lower_left_cell_y],
            cell_zero_origin: [
                grid.x_coord_of_grid_cell_zero,
                grid.y_coord_of_grid_cell_zero,
            ],
            srs_name: grid.srs_name.clone(),
            srs_definition_type: grid.srs_definition_type,
            srs_definition: grid.srs_definition.clone(),
            albers: grid.albers.as_ref().map(|albers| AlbersMetadata {
                datum: albers.datum,
                units: albers.units.clone(),
                first_standard_parallel: albers.first_standard_parallel,
                second_standard_parallel: albers.second_standard_parallel,
                central_meridian: albers.central_meridian,
                latitude_of_projection_origin: albers.latitude_of_projection_origin,
                false_easting: albers.false_easting,
                false_northing: albers.false_northing,
            }),
            time_zone_id: grid.time_zone_id.clone(),
            time_zone_raw_offset: grid.time_zone_raw_offset,
            null_value_f32_bits: grid.null_value.to_bits(),
            interval_seconds: (interval.end - interval.start).num_seconds(),
        })
    }
}

#[derive(Debug, Serialize)]
pub struct RainReceipt {
    pub source: RainSource,
    pub source_path: PathBuf,
    pub source_bytes: u64,
    pub dss_version: String,
    pub window: SimulationWindow,
    pub grid: GridLayout,
    pub intervals: Vec<RainInterval>,
}

#[derive(Debug, PartialEq, Eq)]
struct SourceState {
    bytes: u64,
    modified: SystemTime,
}

impl SourceState {
    fn read(path: &Path) -> RainResult<Self> {
        let metadata = fs::metadata(path)?;
        if !metadata.is_file() {
            return Err(invalid(format!(
                "DSS source is not a regular file: {}",
                path.display()
            )));
        }
        Ok(Self {
            bytes: metadata.len(),
            modified: metadata.modified()?,
        })
    }
}

pub struct Dss6Rain {
    path: PathBuf,
    source: RainSource,
    window: SimulationWindow,
    before: SourceState,
    dss: Dss6File<FileSource>,
    intervals: Vec<IndexedInterval>,
}

impl Dss6Rain {
    /// Index live records from exactly one DSS pathname family. A representative
    /// record supplies A/B/C/F, and the simulation window supplies time limits.
    /// Partial intervals, duplicates, and missing coverage are errors.
    pub fn open(
        path: impl AsRef<Path>,
        source: RainSource,
        window: SimulationWindow,
    ) -> RainResult<Self> {
        Self::open_with_neighbors(path, source, window, 0, 0)
    }

    /// Include the requested number of contiguous source intervals before and
    /// after the simulation window. The counts are explicit because HEC-RAS's
    /// materialization behavior is qualified by release and fixture.
    pub fn open_with_neighbors(
        path: impl AsRef<Path>,
        source: RainSource,
        window: SimulationWindow,
        leading: usize,
        trailing: usize,
    ) -> RainResult<Self> {
        let path = path.as_ref().canonicalize()?;

        let before = SourceState::read(&path)?;
        let dss = Dss6File::open(&path)?;
        if dss.header().is_write_locked() {
            return Err(invalid("DSS source is write-locked"));
        }
        let catalog = dss.catalog()?;
        let mut intervals = Vec::new();
        let mut preceding = Vec::new();
        let mut following = Vec::new();
        for entry in catalog.live() {
            let Ok(pathname) = std::str::from_utf8(&entry.pathname) else {
                continue;
            };
            let Some([a, b, c, d, e, f]) = pathname_parts(pathname) else {
                continue;
            };
            if ![a, b, c, f]
                .into_iter()
                .zip(&source.family)
                .all(|(actual, expected)| actual.eq_ignore_ascii_case(expected))
            {
                continue;
            }
            let start = pathname_date(d)?;
            let end = pathname_date(e)?;
            if start >= end {
                return Err(invalid(format!("Nonpositive DSS interval: {pathname}")));
            }
            let before_window = end <= window.start;
            let after_window = start >= window.end;
            if (before_window && leading == 0) || (after_window && trailing == 0) {
                continue;
            }
            let info_word = byte_offset_word(entry.info_address)
                .ok_or_else(|| invalid(format!("Invalid DSS info address for {pathname}")))?;
            let record = IndexedInterval {
                interval: RainInterval {
                    pathname: pathname.to_owned(),
                    start,
                    end,
                },
                info_word,
                record_type: entry.record_type,
            };
            if before_window {
                preceding.push(record);
            } else if after_window {
                following.push(record);
            } else {
                intervals.push(record);
            }
        }
        validate_coverage(window, &mut intervals)?;
        let mut selected = select_neighbors(preceding, window.start, leading, true)?;
        selected.extend(intervals);
        selected.extend(select_neighbors(following, window.end, trailing, false)?);
        let result = Self {
            path,
            source,
            window,
            before,
            dss,
            intervals: selected,
        };
        result.ensure_unchanged()?;
        Ok(result)
    }

    pub fn intervals(&self) -> impl ExactSizeIterator<Item = &RainInterval> {
        self.intervals.iter().map(|record| &record.interval)
    }

    /// Decode one grid at a time in ascending interval order. The consumer receives
    /// source f32 values in lower-row-first, x-fastest order, with DSS missingness
    /// available through Grid::is_missing. The receipt is returned only on success.
    pub fn decode(
        &self,
        mut consume: impl FnMut(&RainInterval, &Grid) -> RainResult<()>,
    ) -> RainResult<RainReceipt> {
        self.ensure_unchanged()?;
        let mut common = None;
        for record in &self.intervals {
            let path = &record.interval.pathname;
            let info = self
                .dss
                .read_info(record.info_word, path.len().try_into()?)?;
            if info.record_type != record.record_type
                || !info.pathname.eq_ignore_ascii_case(path.as_bytes())
            {
                return Err(invalid(format!(
                    "DSS catalog and info block disagree: {path}"
                )));
            }
            let grid = self
                .dss
                .decode_grid_info(&info)
                .map_err(|err| invalid(format!("Could not decode {path}: {err}")))?;
            let layout = GridLayout::from_grid(&grid, &record.interval)?;
            match common.as_ref() {
                Some(expected) if expected != &layout => {
                    return Err(invalid(format!(
                        "Grid metadata changed within the simulation window: {path}"
                    )));
                }
                Some(_) => {}
                None => common = Some(layout),
            }
            consume(&record.interval, &grid)?;
        }
        self.ensure_unchanged()?;
        Ok(RainReceipt {
            source: self.source.clone(),
            source_path: self.path.clone(),
            source_bytes: self.before.bytes,
            dss_version: self.dss.header().version_string.clone(),
            window: self.window,
            grid: common.ok_or_else(|| invalid("No DSS grids decoded"))?,
            intervals: self.intervals().cloned().collect(),
        })
    }

    /// Project the verified Bald Eagle p06 source window into native precipitation
    /// event rows. Values are top-row-first float32 inches. Timestamps are
    /// fixed ASCII with the DSS interval end and a millisecond suffix.
    pub fn decode_p06_event(
        &self,
        mut consume: impl FnMut(&[u8; 22], &[f32]) -> RainResult<()>,
    ) -> RainResult<RainReceipt> {
        if self
            .intervals()
            .take_while(|row| row.end <= self.window.start)
            .count()
            != 2
            || self.intervals().last().map(|row| row.end) != Some(self.window.end)
        {
            return Err(invalid(
                "The p06 event window requires two leading intervals and no trailing intervals",
            ));
        }
        if self.source.ratio.is_some_and(|ratio| ratio != 1.0) {
            return Err(invalid(
                "Precipitation ratio must be unity for the p06 event profile",
            ));
        }
        // HEC-RAS 7.0.1 p06 comparison established this rounded f32 multiplier.
        const NATIVE_MM_TO_IN: f32 = 0.0393701;
        let mut values = Vec::new();
        self.decode(|interval, grid| {
            if !grid.data_units.eq_ignore_ascii_case("mm")
                || (interval.end - interval.start).num_seconds() != 3600
            {
                return Err(invalid(
                    "The p06 event profile requires hourly millimeter amounts",
                ));
            }
            let timestamp = interval.end.format("%d%b%Y %H:%M:%S.000").to_string();
            let timestamp: &[u8; 22] = timestamp
                .as_bytes()
                .try_into()
                .map_err(|_| invalid("Event timestamp must occupy exactly 22 ASCII bytes"))?;
            values.clear();
            for row in grid.data.chunks_exact(grid.nx).rev() {
                for &sample in row {
                    let value = if grid.is_missing(sample) {
                        0.0
                    } else if sample.is_finite() && sample >= 0.0 {
                        sample * NATIVE_MM_TO_IN
                    } else {
                        return Err(invalid(format!(
                            "Invalid precipitation amount in {}",
                            interval.pathname
                        )));
                    };
                    values.push(value);
                }
            }
            consume(timestamp, &values)
        })
    }
    fn ensure_unchanged(&self) -> RainResult<()> {
        if SourceState::read(&self.path)? != self.before {
            return Err(invalid(format!(
                "DSS source changed during the read: {}",
                self.path.display()
            )));
        }
        Ok(())
    }
}
