//! Native port of `radioinspector.automatic_detection.detect_regions` with the
//! input checks of the `automatic_detection_regions` research method.

use crate::{DetectedRegion, DetectionRequest};
use chrono::{Datelike, NaiveDate, NaiveDateTime};
use serde_json::{Map, Value};
use std::{cmp::Ordering, io};
use unicode_general_category::{GeneralCategory, get_general_category};

/// Upper bound shared with the Python worker protocol.
const MAX_REQUEST_BYTES: usize = 16 * 1024 * 1024;
const MAX_POINTS: usize = MAX_REQUEST_BYTES / 4;

/// Failure with the status and code of the Python research method.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct DetectionError {
    pub status: u16,
    pub code: &'static str,
    pub message: String,
}

type Result<T> = std::result::Result<T, DetectionError>;

fn protocol(message: impl Into<String>) -> DetectionError {
    DetectionError {
        status: 400,
        code: "protocol_error",
        message: message.into(),
    }
}

fn resource_limit(message: &str) -> DetectionError {
    DetectionError {
        status: 413,
        code: "resource_limit",
        message: message.into(),
    }
}

/// Counts serialized bytes without keeping a copy of the sweep.
struct ByteCount(usize);

impl io::Write for ByteCount {
    fn write(&mut self, bytes: &[u8]) -> io::Result<usize> {
        self.0 += bytes.len();
        if self.0 > MAX_REQUEST_BYTES {
            return Err(io::Error::other("request byte limit"));
        }
        Ok(bytes.len())
    }
    fn flush(&mut self) -> io::Result<()> {
        Ok(())
    }
}

fn finite(value: &Value, field: &str) -> Result<f64> {
    match value {
        Value::Number(number) => number.as_str().parse::<f64>().ok(),
        _ => None,
    }
    .filter(|number| number.is_finite())
    .ok_or_else(|| protocol(format!("{field} must contain finite numbers")))
}

fn check_numbers(sweep: &Value) -> Result<()> {
    let mut pending = vec![sweep];
    while let Some(value) = pending.pop() {
        match value {
            Value::Number(number)
                if number.as_str().contains(['.', 'e', 'E'])
                    && !number.as_str().parse::<f64>().is_ok_and(f64::is_finite) =>
            {
                return Err(protocol("Non-finite JSON number"));
            }
            Value::Array(items) => pending.extend(items),
            Value::Object(items) => pending.extend(items.values()),
            _ => {}
        }
    }
    Ok(())
}

fn record<'a>(value: &'a Value, fields: &[&str], label: &str) -> Result<&'a Map<String, Value>> {
    value
        .as_object()
        .filter(|object| fields.iter().all(|field| object.contains_key(*field)))
        .ok_or_else(|| protocol(format!("Invalid {label} DTO")))
}

/// Python `str.strip()`.
fn strip(text: &str) -> &str {
    text.trim_matches(|ch: char| ch.is_whitespace() || ('\u{1c}'..='\u{1f}').contains(&ch))
}

fn text<'a>(value: &'a Value, field: &str) -> Result<&'a str> {
    value
        .as_str()
        .filter(|text| !strip(text).is_empty())
        .ok_or_else(|| protocol(format!("{field} must be a non-empty string")))
}

fn array<'a>(value: &'a Value, field: &str) -> Result<&'a [Value]> {
    value
        .as_array()
        .map(Vec::as_slice)
        .ok_or_else(|| protocol(format!("{field} must be an array")))
}

fn frequency(value: &Value) -> Option<u64> {
    let token = value.as_number()?.as_str();
    if token.contains(['.', 'e', 'E']) {
        return None;
    }
    // Python reads the integer token `-0` as zero.
    if token == "-0" {
        return Some(0);
    }
    token.parse().ok()
}

fn frequencies(values: &[Value]) -> Result<Vec<u64>> {
    let invalid = || protocol("Detection frequencies must be nondecreasing integer Hz");
    let parsed = values
        .iter()
        .map(frequency)
        .collect::<Option<Vec<_>>>()
        .ok_or_else(invalid)?;
    if parsed.is_sorted() {
        Ok(parsed)
    } else {
        Err(invalid())
    }
}

/// `YYYY-MM-DDTHH:MM:SS[.f{1,6}]Z`, where Python's `\d` admits any decimal digit.
fn has_utc_shape(text: &str) -> bool {
    let digit = |ch: char| get_general_category(ch) == GeneralCategory::DecimalNumber;
    let Some(body) = text.strip_suffix('Z') else {
        return false;
    };
    let (whole, fraction) = match body.split_once('.') {
        Some((whole, fraction)) => (whole, Some(fraction)),
        None => (body, None),
    };
    let shape = "dddd-dd-ddTdd:dd:dd";
    whole.chars().count() == shape.len()
        && whole.chars().zip(shape.chars()).all(
            |(ch, want)| {
                if want == 'd' { digit(ch) } else { ch == want }
            },
        )
        && fraction.is_none_or(|fraction| {
            (1..=6).contains(&fraction.chars().count()) && fraction.chars().all(digit)
        })
}

fn utc(value: &Value) -> Result<NaiveDateTime> {
    let text = value
        .as_str()
        .filter(|text| has_utc_shape(text))
        .ok_or_else(|| protocol("Detection interval must contain UTC microsecond timestamps"))?;
    parse_utc(text).ok_or_else(|| protocol("Invalid detection UTC interval"))
}

fn parse_utc(text: &str) -> Option<NaiveDateTime> {
    if !text.is_ascii() {
        return None;
    }
    let field = |start: usize, end: usize| text.get(start..end)?.parse::<u32>().ok();
    let year = field(0, 4)? as i32;
    let date = NaiveDate::from_ymd_opt(year, field(5, 7)?, field(8, 10)?)?;
    if date.year() < 1 {
        return None;
    }
    let fraction = text.get(20..text.len() - 1).unwrap_or("");
    let micros = format!("{fraction:0<6}").parse().ok()?;
    date.and_hms_micro_opt(field(11, 13)?, field(14, 16)?, field(17, 19)?, micros)
}

/// Contiguous runs at or above the threshold, strongest first. The bandwidth
/// spans the run; a single point uses the nearest positive neighbour step.
pub fn detect_regions(request: &DetectionRequest) -> Result<Vec<DetectedRegion>> {
    serde_json::to_writer(ByteCount(0), &request.sweep)
        .map_err(|_| resource_limit("Request byte limit exceeded"))?;
    check_numbers(&request.sweep)?;
    let threshold = request.threshold_dbm;
    if !threshold.is_finite() {
        return Err(protocol("threshold_dbm must contain finite numbers"));
    }
    if !(-300.0..=100.0).contains(&threshold) {
        return Err(protocol("threshold_dbm must be in -300..100"));
    }
    if !(1..=100).contains(&request.maximum) {
        return Err(protocol("maximum must be an integer in 1..100"));
    }
    let sweep = record(
        &request.sweep,
        &[
            "id",
            "session_id",
            "stream_id",
            "interval",
            "frequencies_hz",
            "levels",
            "level_unit",
        ],
        "detection sweep",
    )?;
    text(&sweep["id"], "sweep.id")?;
    for key in ["session_id", "stream_id"] {
        let owner = text(&sweep[key], &format!("sweep.{key}"))?;
        if owner != strip(owner) {
            return Err(protocol("Source ownership must not require normalization"));
        }
    }
    if sweep["level_unit"] != "dBm" {
        return Err(protocol("Automatic detection requires original dBm"));
    }
    if sweep
        .get("settings")
        .is_some_and(|value| !value.is_object())
    {
        return Err(protocol("sweep.settings must be an object"));
    }
    let hz = array(&sweep["frequencies_hz"], "frequencies_hz")?;
    let levels = array(&sweep["levels"], "levels")?;
    if hz.is_empty() || hz.len() != levels.len() {
        return Err(protocol(
            "Source frequency/level dimensions must match and be non-empty",
        ));
    }
    if hz.len() > MAX_POINTS {
        return Err(resource_limit("Source point budget exceeded"));
    }
    let hz = frequencies(hz)?;
    let levels = levels
        .iter()
        .map(|level| finite(level, "levels"))
        .collect::<Result<Vec<_>>>()?;
    let interval = record(
        &sweep["interval"],
        &["started_at", "ended_at"],
        "detection interval",
    )?;
    let started = utc(&interval["started_at"])?;
    if utc(&interval["ended_at"])? < started {
        return Err(protocol("Detection interval is reversed"));
    }

    let mut regions = Vec::new();
    let mut index = 0;
    while index < levels.len() {
        if levels[index] < threshold {
            index += 1;
            continue;
        }
        let start = index;
        let mut peak = index;
        while index < levels.len() && levels[index] >= threshold {
            // The first of equal peaks wins, as with Python `max`.
            if levels[index] > levels[peak] {
                peak = index;
            }
            index += 1;
        }
        let end = index - 1;
        let mut bandwidth = hz[end] - hz[start];
        if bandwidth == 0 {
            let before = start.checked_sub(1).map(|i| hz[start] - hz[i]);
            let after = hz.get(end + 1).map(|next| next - hz[end]);
            bandwidth = [before, after]
                .into_iter()
                .flatten()
                .filter(|step| *step > 0)
                .min()
                .unwrap_or(1);
        }
        regions.push(DetectedRegion {
            center_frequency_hz: hz[peak],
            bandwidth_hz: bandwidth,
            peak_level: levels[peak],
            score: levels[peak] - threshold,
        });
    }
    // `partial_cmp` keeps -0.0 and 0.0 equal; the stable sort keeps run order.
    regions.sort_by(|a, b| {
        b.peak_level
            .partial_cmp(&a.peak_level)
            .unwrap_or(Ordering::Equal)
            .then(a.center_frequency_hz.cmp(&b.center_frequency_hz))
    });
    regions.truncate(usize::from(request.maximum));
    Ok(regions)
}
