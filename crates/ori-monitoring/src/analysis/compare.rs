//! Native ports of `sweep-comparison`, `sweep-average-comparison` and
//! `sweep-average-change-detection` (`radioinspector.sweep_comparison`,
//! `radioinspector.sweep_average`). Named references reuse `compare_sweeps`.

use super::common::{
    MAX_COMPARISON_POINTS, MAX_SAFE_FREQUENCY_HZ, SourceSweep, check_compatibility, fields, finite,
    float, floats, integer, python_strip, text_id,
};
use super::{Analysis, Error, Input, Result, Sources};
use serde_json::{Map, Value};
use std::collections::HashSet;

pub const ANALYSES: &[Analysis] = &[
    Analysis::with_sources("compare_sweeps", compare, compare_sources),
    Analysis::with_sources("sweep_average_comparison", average, average_sources),
    Analysis::with_sources(
        "sweep_average_change_detection",
        change_detection,
        detection_sources,
    ),
];

const MAX_RESPONSE_BYTES: usize = 2_000_000;

fn object<const N: usize>(items: [(&str, Value); N]) -> Value {
    Value::Object(
        items
            .into_iter()
            .map(|(key, value)| (key.to_owned(), value))
            .collect(),
    )
}

fn select(ids: Vec<&str>) -> Sources {
    Sources::Ids {
        sweeps: ids.into_iter().map(str::to_owned).collect(),
        candidates: Vec::new(),
    }
}

fn incompatible(message: impl Into<String>) -> Error {
    Error::incompatible("comparison_incompatible", message)
}

fn average_incompatible(message: impl Into<String>) -> Error {
    Error::incompatible("average_reference_incompatible", message)
}

/// Index of the first extreme value, like Python `max`/`min` with a key.
fn first_extreme(values: &[f64], better: impl Fn(f64, f64) -> bool) -> usize {
    (1..values.len()).fold(0, |best, i| {
        if better(values[i], values[best]) {
            i
        } else {
            best
        }
    })
}

fn deltas(reference: &[f64], target: &[f64]) -> Option<Vec<f64>> {
    let deltas: Vec<f64> = target.iter().zip(reference).map(|(t, r)| t - r).collect();
    deltas.iter().all(|d| d.is_finite()).then_some(deltas)
}

fn push_deltas(out: &mut Map<String, Value>, hz: &[Value], deltas: &[f64]) {
    let point = |i: usize| {
        object([
            ("frequency_hz", hz[i].clone()),
            ("delta_db", float(deltas[i])),
        ])
    };
    out.insert("delta_levels".into(), floats(deltas));
    out.insert("delta_unit".into(), "dB".into());
    out.insert(
        "max_increase".into(),
        point(first_extreme(deltas, |a, b| a > b)),
    );
    out.insert(
        "min_change".into(),
        point(first_extreme(deltas, |a, b| a < b)),
    );
    out.insert("points".into(), deltas.len().into());
}

// ---------------------------------------------------------------- pair

fn pair_request(payload: &Value) -> Result<(&str, &str)> {
    let request = fields(payload, &["reference_id", "target_id"], &[])
        .ok_or_else(|| Error::invalid("Нужны ровно по одному reference_id и target_id"))?;
    let id = |name: &str| {
        request[name]
            .as_str()
            .filter(|id| !python_strip(id).is_empty())
            .ok_or_else(|| Error::invalid(format!("{name} должен быть непустым ID свипа")))
    };
    Ok((id("reference_id")?, id("target_id")?))
}

fn compare_sources(payload: &Value) -> Sources {
    select(
        pair_request(payload)
            .map(|(a, b)| vec![a, b])
            .unwrap_or_default(),
    )
}

fn compare(input: &Input<'_>) -> Result<Value> {
    let (reference_id, target_id) = pair_request(input.payload)?;
    input.session()?;
    let raw = input.sweep(reference_id)?;
    let reference = SourceSweep::parse(raw)?;
    let raw_target = input.sweep(target_id)?;
    let target = SourceSweep::parse(raw_target)?;
    check_compatibility(input.session_id, &reference, &target).map_err(incompatible)?;
    // Decoded frequencies saturate above i64::MAX, so compare the originals.
    let hz = raw["frequencies_hz"]
        .as_array()
        .map_or(&[][..], Vec::as_slice);
    if raw["frequencies_hz"] != raw_target["frequencies_hz"] {
        return Err(incompatible(
            "Частотные сетки свипов должны совпадать без интерполяции",
        ));
    }
    let deltas = deltas(&reference.levels, &target.levels)
        .ok_or_else(|| incompatible("Разность уровней выходит за конечный числовой диапазон"))?;
    let mut out = Map::new();
    out.insert("session_id".into(), input.session_id.into());
    out.insert("stream_id".into(), reference.stream_id.as_str().into());
    out.insert("reference".into(), reference.measurement().into());
    out.insert("target".into(), target.measurement().into());
    out.insert("frequencies_hz".into(), hz.into());
    push_deltas(&mut out, hz, &deltas);
    Ok(out.into())
}

// ---------------------------------------------------------------- average

struct AverageRequest<'a> {
    references: Vec<&'a str>,
    target: &'a str,
}

impl<'a> AverageRequest<'a> {
    fn parse(payload: &'a Value) -> Result<Self> {
        let request = fields(payload, &["reference_ids", "target_id"], &[])
            .ok_or_else(|| Error::invalid("Разрешены только поля reference_ids и target_id"))?;
        Self::read(request)
    }

    fn read(request: &'a Map<String, Value>) -> Result<Self> {
        let items = request["reference_ids"]
            .as_array()
            .filter(|items| (2..=16).contains(&items.len()))
            .ok_or_else(|| Error::invalid("reference_ids должен содержать от 2 до 16 ID свипов"))?;
        let id = |value: &'a Value| {
            text_id(value, 128).ok_or_else(|| {
                Error::invalid("ID свипа должен быть непустой строкой не длиннее 128 символов")
            })
        };
        let references = items.iter().map(id).collect::<Result<Vec<_>>>()?;
        let target = id(&request["target_id"])?;
        let unique: HashSet<&str> = references.iter().copied().collect();
        if unique.len() != references.len() {
            return Err(Error::invalid("reference_ids не должны повторяться"));
        }
        if unique.contains(target) {
            return Err(Error::invalid(
                "target_id не должен входить в reference_ids",
            ));
        }
        Ok(Self { references, target })
    }

    fn sources(request: Result<Self>) -> Sources {
        select(request.map_or_else(
            |_| Vec::new(),
            |mut request| {
                request.references.push(request.target);
                request.references
            },
        ))
    }
}

fn average_sources(payload: &Value) -> Sources {
    AverageRequest::sources(AverageRequest::parse(payload))
}

/// Correctly rounded sum of finite values, following CPython `math.fsum`.
fn fsum(values: impl Iterator<Item = f64>) -> f64 {
    let mut partials: Vec<f64> = Vec::with_capacity(8);
    for mut x in values {
        let mut kept = 0;
        for i in 0..partials.len() {
            let mut y = partials[i];
            if x.abs() < y.abs() {
                std::mem::swap(&mut x, &mut y);
            }
            let high = x + y;
            let low = y - (high - x);
            if low != 0.0 {
                partials[kept] = low;
                kept += 1;
            }
            x = high;
        }
        partials.truncate(kept);
        partials.push(x);
    }
    let Some(mut high) = partials.pop() else {
        return 0.0;
    };
    while let Some(y) = partials.pop() {
        let x = high;
        high = x + y;
        let low = y - (high - x);
        if low != 0.0 {
            if let Some(&next) = partials.last()
                && ((low < 0.0 && next < 0.0) || (low > 0.0 && next > 0.0))
            {
                let y = low * 2.0;
                let x = high + y;
                if y == x - high {
                    high = x;
                }
            }
            break;
        }
    }
    high
}

/// Equal-weight mean in linear power, bounded by its inputs.
fn mean_power_dbm(values: &[f64]) -> f64 {
    let peak = values[first_extreme(values, |a, b| a > b)];
    let floor = values[first_extreme(values, |a, b| a < b)];
    let scale = std::f64::consts::LN_10 / 10.0;
    let scaled = fsum(values.iter().map(|value| ((value - peak) * scale).exp()));
    let mean = peak + 10.0 * (scaled / values.len() as f64).log10();
    let raised = if mean > floor { mean } else { floor };
    if raised < peak { raised } else { peak }
}

struct Averaged {
    comparison: Value,
    hz: Vec<i64>,
    deltas: Vec<f64>,
}

fn averaged(input: &Input<'_>, request: &AverageRequest<'_>) -> Result<Averaged> {
    input.session()?;
    let load = |id: &str| SourceSweep::parse(input.sweep(id)?);
    let references = request
        .references
        .iter()
        .map(|id| load(id))
        .collect::<Result<Vec<_>>>()?;
    let target = load(request.target)?;
    for sweep in &references {
        check_compatibility(input.session_id, sweep, &target).map_err(average_incompatible)?;
    }
    let hz = &target.frequencies_hz;
    if hz.iter().any(|f| !(0..=MAX_SAFE_FREQUENCY_HZ).contains(f)) {
        return Err(average_incompatible(
            "Частоты свипа выходят за диапазон безопасных целых Hz",
        ));
    }
    let mut column = vec![0.0; references.len()];
    let baseline: Vec<f64> = (0..hz.len())
        .map(|i| {
            for (slot, sweep) in column.iter_mut().zip(&references) {
                *slot = sweep.levels[i];
            }
            mean_power_dbm(&column)
        })
        .collect();
    let deltas = deltas(&baseline, &target.levels)
        .filter(|_| baseline.iter().all(|v| v.is_finite()))
        .ok_or_else(|| {
            average_incompatible("Производные уровни выходят за конечный числовой диапазон")
        })?;
    let start = references
        .iter()
        .min_by_key(|s| s.start_us)
        .unwrap_or(&target);
    let end = references
        .iter()
        .max_by_key(|s| s.end_us)
        .unwrap_or(&target);
    let sources = references
        .iter()
        .map(|s| {
            object([
                ("id", s.id.as_str().into()),
                ("interval", s.interval()),
                ("settings", s.settings.clone()),
            ])
        })
        .collect();
    let grid: Vec<Value> = hz.iter().map(|&f| f.into()).collect();
    let mut out = Map::new();
    out.insert("session_id".into(), input.session_id.into());
    out.insert("stream_id".into(), target.stream_id.as_str().into());
    out.insert("frequencies_hz".into(), grid.clone().into());
    out.insert(
        "reference".into(),
        object([
            ("method", "mean_power".into()),
            ("count", references.len().into()),
            (
                "source_ids",
                request
                    .references
                    .iter()
                    .map(|&id| Value::from(id))
                    .collect(),
            ),
            ("sources", Value::Array(sources)),
            (
                "interval",
                object([
                    ("started_at", start.started_at.as_str().into()),
                    ("ended_at", end.ended_at.as_str().into()),
                ]),
            ),
            ("levels", floats(&baseline)),
            ("level_unit", "dBm".into()),
        ]),
    );
    out.insert("target".into(), target.measurement().into());
    push_deltas(&mut out, &grid, &deltas);
    Ok(Averaged {
        comparison: out.into(),
        hz: target.frequencies_hz,
        deltas,
    })
}

fn average(input: &Input<'_>) -> Result<Value> {
    Ok(averaged(input, &AverageRequest::parse(input.payload)?)?.comparison)
}

// ---------------------------------------------------------------- detection

fn detection_request(payload: &Value) -> Result<(AverageRequest<'_>, f64, usize)> {
    let request = fields(
        payload,
        &[
            "reference_ids",
            "target_id",
            "minimum_increase_db",
            "minimum_bins",
        ],
        &[],
    )
    .ok_or_else(|| {
        Error::invalid(
            "Разрешены только reference_ids, target_id, minimum_increase_db и minimum_bins",
        )
    })?;
    let sources = AverageRequest::read(request)?;
    let threshold = finite(&request["minimum_increase_db"])
        .filter(|v| (0.0..=120.0).contains(v))
        .ok_or_else(|| {
            Error::invalid("minimum_increase_db должен быть конечным числом от 0 до 120 dB")
        })?;
    let bins = integer(&request["minimum_bins"])
        .filter(|v| (1..=MAX_COMPARISON_POINTS as i64).contains(v))
        .ok_or_else(|| Error::invalid("minimum_bins должен быть целым числом от 1 до 16384"))?;
    Ok((sources, threshold, bins as usize))
}

fn detection_sources(payload: &Value) -> Sources {
    AverageRequest::sources(detection_request(payload).map(|(request, _, _)| request))
}

fn regions(hz: &[i64], deltas: &[f64], threshold: f64, minimum: usize) -> Vec<Value> {
    let mut regions = Vec::new();
    let mut start = 0;
    while start < deltas.len() {
        if deltas[start] < threshold {
            start += 1;
            continue;
        }
        let count = deltas[start..]
            .iter()
            .take_while(|&&d| d >= threshold)
            .count();
        if count >= minimum {
            let end = start + count - 1;
            let peak = start + first_extreme(&deltas[start..=end], |a, b| a > b);
            regions.push(object([
                ("start_index", start.into()),
                ("end_index", end.into()),
                ("start_frequency_hz", hz[start].into()),
                ("end_frequency_hz", hz[end].into()),
                ("peak_index", peak.into()),
                ("peak_frequency_hz", hz[peak].into()),
                ("peak_increase_db", float(deltas[peak])),
                ("bin_count", count.into()),
            ]));
        }
        start += count;
    }
    regions
}

fn string_bytes(text: &str) -> usize {
    2 + text
        .bytes()
        .map(|byte| match byte {
            b'"' | b'\\' | b'\n' | b'\r' | b'\t' | 0x08 | 0x0c => 2,
            0..0x20 => 6,
            _ => 1,
        })
        .sum::<usize>()
}

/// UTF-8 length of `json.dumps(value, ensure_ascii=False)`; stops counting
/// once the budget is exceeded.
fn json_bytes(value: &Value, total: &mut usize) -> Result<()> {
    if *total > MAX_RESPONSE_BYTES {
        return Ok(());
    }
    match value {
        Value::Null => *total += 4,
        Value::Bool(flag) => *total += if *flag { 4 } else { 5 },
        Value::String(text) => *total += string_bytes(text),
        Value::Number(_) => {
            *total += crate::python_canonical_json(value)
                .map_err(|_| Error::internal())?
                .len();
        }
        Value::Array(items) => {
            *total += 2 + 2 * items.len().saturating_sub(1);
            for item in items {
                json_bytes(item, total)?;
            }
        }
        Value::Object(map) => {
            *total += 2 + 2 * map.len().saturating_sub(1);
            for (key, item) in map {
                *total += string_bytes(key) + 2;
                json_bytes(item, total)?;
            }
        }
    }
    Ok(())
}

fn change_detection(input: &Input<'_>) -> Result<Value> {
    let (request, threshold, minimum) = detection_request(input.payload)?;
    let Averaged {
        comparison,
        hz,
        deltas,
    } = averaged(input, &request)?;
    let regions = regions(&hz, &deltas, threshold, minimum);
    let count = regions.len();
    let result = object([
        ("comparison", comparison),
        (
            "detection",
            object([
                ("minimum_increase_db", float(threshold)),
                ("minimum_bins", minimum.into()),
                ("regions", Value::Array(regions)),
                ("count", count.into()),
            ]),
        ),
    ]);
    // Clients bound the whole API envelope, so nothing is truncated.
    let mut bytes = format!(
        r#"{{"contract": "{}", "contract_version": {}, "data": }}"#,
        ori_contracts::CONTRACT_NAME,
        ori_contracts::CONTRACT_VERSION
    )
    .len();
    json_bytes(&result, &mut bytes)?;
    if bytes > MAX_RESPONSE_BYTES {
        return Err(average_incompatible(format!(
            "Производный ответ превышает {MAX_RESPONSE_BYTES} байт UTF-8; данные не усечены. Выберите меньше источников или увеличьте minimum_bins"
        )));
    }
    Ok(result)
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn fsum_rounds_once() {
        assert_eq!(fsum([0.1; 10].into_iter()), 1.0);
        assert_eq!(fsum([1e100, 1.0, -1e100, 1e-100].into_iter()), 1.0);
        assert_eq!(fsum([1e16, 1.0, 1e-16].into_iter()), 10000000000000002.0);
    }

    #[test]
    fn json_length_matches_python() {
        // len(json.dumps(v, ensure_ascii=False).encode())
        let value = json!({"a": [1, 2.5, 1e-7, null, true, false, "я\"\n\u{1}"], "b": {}});
        let mut total = 0;
        json_bytes(&value, &mut total).unwrap();
        assert_eq!(
            total,
            r#"{"a": [1, 2.5, 1e-07, null, true, false, "я\"\n\u0001"], "b": {}}"#.len()
        );
    }

    #[test]
    fn oversized_detection_is_refused() {
        // Python measures 1444 bytes with empty padding; it appears three times.
        let run = |id: &str| {
            let sweep = |id: &str, odd: f64| {
                json!({"id": id, "session_id": "s", "stream_id": "x",
                    "interval": {"started_at": "2026-01-01T00:00:00Z", "ended_at": "2026-01-01T00:00:01Z"},
                    "frequencies_hz": [0, 1, 2, 3],
                    "levels": [-90.0, odd, -90.0, odd],
                    "level_unit": "dBm", "settings": {"a": "x".repeat(666_185)}})
            };
            let sweeps = [sweep("a", -90.0), sweep("b", -90.0), sweep(id, -80.0)];
            let session = json!({"id": "s"});
            let payload = json!({"reference_ids": ["a", "b"], "target_id": id,
                "minimum_increase_db": 5, "minimum_bins": 1});
            change_detection(&Input {
                session_id: "s",
                session: &session,
                sweeps: &sweeps,
                candidates: &[],
                payload: &payload,
            })
        };
        assert_eq!(run("tt").unwrap()["detection"]["count"], 2);
        assert_eq!(
            run("ttt").unwrap_err().code,
            "average_reference_incompatible"
        );
    }
}
