//! Native ports of sweep-threshold, sweep-three-thresholds and sweep-mask-analysis.
//!
//! Each analysis compares one archived dBm sweep with a threshold line and
//! reports the maximal runs of bins strictly above it. See
//! `docs/native-thresholds.md`.

use super::common::{
    MAX_SAFE_FREQUENCY_HZ, SourceSweep, check_compatibility, fields, finite, float, floats,
    integer, text_id,
};
use super::{Analysis, Error, Input, Result};
use crate::exceedance::{MAX_MASK_BYTES, parse_spectral_mask, validate_threshold_parameters};
use ori_contracts::CodecError;
use serde_json::{Map, Value};

pub const ANALYSES: &[Analysis] = &[
    Analysis::new("sweep_threshold", sweep_threshold),
    Analysis::new("sweep_three_thresholds", sweep_three_thresholds),
    Analysis::new("sweep_mask_analysis", sweep_mask_analysis),
];

const BAD_ID: &str = "sweep_id должен быть непустым ID свипа";
const OVERFLOW: &str = "Производные уровни выходят за конечный числовой диапазон";
const UNSAFE_HZ: &str = "Частоты свипа выходят за диапазон безопасных целых Hz";
const COMPARISON: &str = "strictly_greater";

fn object<const N: usize>(entries: [(&str, Value); N]) -> Map<String, Value> {
    entries
        .into_iter()
        .map(|(key, value)| (key.to_owned(), value))
        .collect()
}

fn load<'a>(input: &Input<'a>, id: &str) -> Result<(&'a Value, SourceSweep)> {
    input.session()?;
    let raw = input.sweep(id)?;
    Ok((raw, SourceSweep::parse(raw)?))
}

fn gate(session_id: &str, sweep: &SourceSweep, code: &'static str) -> Result<()> {
    check_compatibility(session_id, sweep, sweep)
        .map_err(|message| Error::incompatible(code, message))
}

fn safe_grid(sweep: &SourceSweep, code: &'static str) -> Result<()> {
    if sweep
        .frequencies_hz
        .iter()
        .any(|hz| !(0..=MAX_SAFE_FREQUENCY_HZ).contains(hz))
    {
        return Err(Error::incompatible(code, UNSAFE_HZ));
    }
    Ok(())
}

fn excess_over(levels: &[f64], threshold: &[f64], code: &'static str) -> Result<Vec<f64>> {
    let excess: Vec<f64> = levels
        .iter()
        .zip(threshold)
        .map(|(level, boundary)| level - boundary)
        .collect();
    if threshold
        .iter()
        .chain(&excess)
        .any(|value| !value.is_finite())
    {
        return Err(Error::incompatible(code, OVERFLOW));
    }
    Ok(excess)
}

/// Fields every result of this group shares. The grid is copied verbatim.
fn source(session_id: &str, raw: &Value, sweep: &SourceSweep) -> Map<String, Value> {
    object([
        ("session_id", session_id.into()),
        ("stream_id", sweep.stream_id.clone().into()),
        ("sweep", Value::Object(sweep.measurement())),
        ("frequencies_hz", raw["frequencies_hz"].clone()),
        ("level_unit", "dBm".into()),
        ("delta_unit", "dB".into()),
        ("points", sweep.frequencies_hz.len().into()),
    ])
}

/// Maximal positive runs; endpoints are inclusive and peak ties keep the first bin.
fn add_exceedance(target: &mut Map<String, Value>, raw: &Value, excess: &[f64]) {
    let grid = &raw["frequencies_hz"];
    let mut regions = Vec::new();
    let mut total = 0;
    let mut index = 0;
    while index < excess.len() {
        if excess[index] <= 0.0 {
            index += 1;
            continue;
        }
        let (start, mut peak) = (index, index);
        index += 1;
        while index < excess.len() && excess[index] > 0.0 {
            if excess[index] > excess[peak] {
                peak = index;
            }
            index += 1;
        }
        let end = index - 1;
        total += index - start;
        regions.push(Value::Object(object([
            ("start_index", start.into()),
            ("end_index", end.into()),
            ("start_frequency_hz", grid[start].clone()),
            ("end_frequency_hz", grid[end].clone()),
            ("peak_index", peak.into()),
            ("peak_frequency_hz", grid[peak].clone()),
            ("peak_excess_db", float(excess[peak])),
            ("points", (index - start).into()),
        ])));
    }
    target.insert("excess_levels".into(), floats(excess));
    target.insert("exceedance_points".into(), total.into());
    target.insert("region_count".into(), regions.len().into());
    target.insert("regions".into(), Value::Array(regions));
}

fn median(values: &[f64], ordered: &mut Vec<f64>) -> f64 {
    ordered.clear();
    ordered.extend_from_slice(values);
    // A stable sort keeps the input order of -0.0 and 0.0, like Python.
    ordered.sort_by(|a, b| a.partial_cmp(b).unwrap_or(std::cmp::Ordering::Equal));
    let middle = ordered.len() / 2;
    if ordered.len() % 2 == 1 {
        return ordered[middle];
    }
    let (low, high) = (ordered[middle - 1], ordered[middle]);
    // Halve first only near overflow, so that subnormal values survive.
    if low.abs().max(high.abs()) > f64::MAX / 2.0 {
        low / 2.0 + high / 2.0
    } else {
        (low + high) / 2.0
    }
}

fn sweep_threshold(input: &Input<'_>) -> Result<Value> {
    const CODE: &str = "threshold_incompatible";
    let payload = fields(
        input.payload,
        &["sweep_id", "window_points", "margin_db"],
        &[],
    )
    .ok_or_else(|| Error::invalid("Нужны ровно по одному sweep_id, window_points и margin_db"))?;
    let id = text_id(&payload["sweep_id"], usize::MAX).ok_or_else(|| Error::invalid(BAD_ID))?;
    let (window, margin) =
        validate_threshold_parameters(&payload["window_points"], &payload["margin_db"])
            .map_err(Error::invalid)?;
    let (raw, sweep) = load(input, id)?;
    gate(input.session_id, &sweep, CODE)?;
    let points = sweep.levels.len();
    if points < 3 {
        return Err(Error::incompatible(
            CODE,
            "Для адаптивного порога нужны хотя бы 3 точки",
        ));
    }
    let radius = (window / 2) as usize;
    let mut ordered = Vec::with_capacity(window as usize);
    let baseline: Vec<f64> = (0..points)
        .map(|index| {
            let end = (index + radius + 1).min(points);
            median(
                &sweep.levels[index.saturating_sub(radius)..end],
                &mut ordered,
            )
        })
        .collect();
    let threshold: Vec<f64> = baseline.iter().map(|level| level + margin).collect();
    let excess = excess_over(&sweep.levels, &threshold, CODE)?;

    let mut result = source(input.session_id, raw, &sweep);
    result.insert(
        "parameters".into(),
        Value::Object(object([
            ("method", "rolling_median".into()),
            ("window_points", window.into()),
            ("margin_db", float(margin)),
            ("edge_policy", "clip".into()),
            ("comparison", COMPARISON.into()),
        ])),
    );
    result.insert("baseline_levels".into(), floats(&baseline));
    result.insert("threshold_levels".into(), floats(&threshold));
    add_exceedance(&mut result, raw, &excess);
    Ok(Value::Object(result))
}

fn sweep_three_thresholds(input: &Input<'_>) -> Result<Value> {
    const CODE: &str = "three_thresholds_incompatible";
    let payload = fields(input.payload, &["sweep_id", "levels_dbm"], &[])
        .ok_or_else(|| Error::invalid("Разрешены только поля sweep_id и levels_dbm"))?;
    let id = text_id(&payload["sweep_id"], 128).ok_or_else(|| {
        Error::invalid("ID свипа должен быть непустой строкой не длиннее 128 символов")
    })?;
    let levels = payload["levels_dbm"]
        .as_array()
        .filter(|levels| levels.len() == 3)
        .ok_or_else(|| Error::invalid("levels_dbm должен содержать ровно три конечных числа dBm"))?
        .iter()
        .map(finite)
        .collect::<Option<Vec<_>>>()
        .ok_or_else(|| Error::invalid("Каждый уровень порога должен быть конечным числом dBm"))?;
    let (raw, sweep) = load(input, id)?;
    gate(input.session_id, &sweep, CODE)?;
    safe_grid(&sweep, CODE)?;
    let mut lines = Vec::with_capacity(3);
    for (index, level) in levels.into_iter().enumerate() {
        let excess = excess_over(&sweep.levels, &vec![level; sweep.levels.len()], CODE)?;
        let mut line = object([
            ("id", format!("line-{}", index + 1).into()),
            ("level_dbm", float(level)),
        ]);
        add_exceedance(&mut line, raw, &excess);
        lines.push(Value::Object(line));
    }
    let mut result = source(input.session_id, raw, &sweep);
    result.insert("method".into(), "three_horizontal".into());
    result.insert("comparison".into(), COMPARISON.into());
    result.insert("lines".into(), Value::Array(lines));
    Ok(Value::Object(result))
}

/// Whether `NaN`, `Infinity` or `-Infinity` appears outside JSON strings.
fn has_constant(text: &str) -> bool {
    let bytes = text.as_bytes();
    let (mut index, mut quoted) = (0, false);
    while index < bytes.len() {
        match bytes[index] {
            b'\\' if quoted => index += 1,
            b'"' => quoted = !quoted,
            b'N' | b'I' if !quoted => {
                let rest = &bytes[index..];
                if rest.starts_with(b"NaN") || rest.starts_with(b"Infinity") {
                    return true;
                }
            }
            _ => {}
        }
        index += 1;
    }
    false
}

fn parse_mask(text: &str) -> Result<Value> {
    if text.len() > MAX_MASK_BYTES {
        return Err(Error::invalid(format!(
            "Маска должна занимать не более {MAX_MASK_BYTES} байт UTF-8"
        )));
    }
    let document =
        ori_contracts::parse_json_value(text.as_bytes(), MAX_MASK_BYTES).map_err(|error| {
            Error::invalid(match &error {
                CodecError::Invalid(reason) if reason == "duplicate JSON key" => {
                    "Поля JSON не должны повторяться"
                }
                CodecError::Invalid(reason) if reason == "nonfinite JSON number" => {
                    "JSON не должен содержать неконечные числа"
                }
                _ if has_constant(text) => "JSON не должен содержать NaN или Infinity",
                _ => "Некорректный JSON UTF-8",
            })
        })?;
    parse_spectral_mask(&document).map_err(Error::invalid)
}

fn interpolate(hz: i64, (left_hz, low): (i64, f64), (right_hz, high): (i64, f64)) -> f64 {
    if hz == left_hz || low == high {
        return low;
    }
    if hz == right_hz {
        return high;
    }
    let weight = (hz - left_hz) as f64 / (right_hz - left_hz) as f64;
    // Opposite signs use a convex sum, since `high - low` could overflow.
    if (low >= 0.0) == (high >= 0.0) {
        low + (high - low) * weight
    } else {
        low * (1.0 - weight) + high * weight
    }
}

fn sweep_mask_analysis(input: &Input<'_>) -> Result<Value> {
    const CODE: &str = "mask_incompatible";
    let payload = fields(input.payload, &["sweep_id", "mask_json"], &[])
        .ok_or_else(|| Error::invalid("Разрешены только поля sweep_id и mask_json"))?;
    let id = text_id(&payload["sweep_id"], usize::MAX).ok_or_else(|| Error::invalid(BAD_ID))?;
    let text = payload["mask_json"]
        .as_str()
        .ok_or_else(|| Error::invalid("mask_json должен быть строкой JSON UTF-8"))?;
    // Python looks the sweep up before it parses the mask document.
    let (raw, sweep) = load(input, id)?;
    let mask = parse_mask(text)?;
    gate(input.session_id, &sweep, CODE)?;
    safe_grid(&sweep, CODE)?;
    let vertices: Vec<(i64, f64)> = mask["vertices"]
        .as_array()
        .into_iter()
        .flatten()
        .filter_map(|vertex| {
            Some((
                integer(&vertex["frequency_hz"])?,
                finite(&vertex["limit_dbm"])?,
            ))
        })
        .collect();
    let grid = &sweep.frequencies_hz;
    if grid[0] < vertices[0].0 || grid[grid.len() - 1] > vertices[vertices.len() - 1].0 {
        return Err(Error::incompatible(
            CODE,
            "Маска должна полностью покрывать частоты свипа без экстраполяции",
        ));
    }
    let mut segment = 0;
    let threshold: Vec<f64> = grid
        .iter()
        .map(|&hz| {
            while segment < vertices.len() - 2 && hz > vertices[segment + 1].0 {
                segment += 1;
            }
            interpolate(hz, vertices[segment], vertices[segment + 1])
        })
        .collect();
    let excess = excess_over(&sweep.levels, &threshold, CODE)?;
    let mut result = source(input.session_id, raw, &sweep);
    result.insert("mask".into(), mask);
    result.insert("threshold_levels".into(), floats(&threshold));
    result.insert("comparison".into(), COMPARISON.into());
    add_exceedance(&mut result, raw, &excess);
    Ok(Value::Object(result))
}
