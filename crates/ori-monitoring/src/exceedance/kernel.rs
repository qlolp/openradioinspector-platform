//! Per-sweep threshold lines and the regions above them.

use super::{MAX_COMPARISON_POINTS, MAX_FREQUENCY_HZ};
use crate::period::{PeriodSweepInput, acquisition_settings_key};
use serde_json::Value;

pub(super) struct KernelSweep {
    pub(super) low: f64,
    pub(super) high: f64,
    pub(super) excess: Vec<f64>,
    pub(super) regions: Vec<Region>,
    pub(super) settings_key: String,
}

#[derive(Clone)]
pub(super) struct Region {
    pub(super) start_index: usize,
    pub(super) end_index: usize,
    pub(super) start_frequency_hz: i64,
    pub(super) end_frequency_hz: i64,
    pub(super) peak_frequency_hz: i64,
    pub(super) peak_excess_db: f64,
    pub(super) points: usize,
}

pub(super) fn exact6(value: f64) -> f64 {
    // Python `round(value, 6)` rounds the original float, not `value * 1e6`.
    format!("{value:.6}").parse().expect("six-decimal level")
}

fn median(values: &[f64]) -> f64 {
    let mut ordered = values.to_vec();
    ordered.sort_by(f64::total_cmp);
    let middle = ordered.len() / 2;
    if ordered.len() % 2 == 1 {
        return ordered[middle];
    }
    let low = ordered[middle - 1];
    let high = ordered[middle];
    if low.abs().max(high.abs()) > f64::MAX / 2.0 {
        low / 2.0 + high / 2.0
    } else {
        (low + high) / 2.0
    }
}

fn exceedance_regions(frequencies: &[i64], excess: &[f64]) -> Vec<Region> {
    let mut regions = Vec::new();
    let mut index = 0;
    while index < excess.len() {
        if excess[index] <= 0.0 {
            index += 1;
            continue;
        }
        let start = index;
        let mut peak = index;
        index += 1;
        while index < excess.len() && excess[index] > 0.0 {
            if excess[index] > excess[peak] {
                peak = index;
            }
            index += 1;
        }
        let end = index - 1;
        regions.push(Region {
            start_index: start,
            end_index: end,
            start_frequency_hz: frequencies[start],
            end_frequency_hz: frequencies[end],
            peak_frequency_hz: frequencies[peak],
            peak_excess_db: excess[peak],
            points: end - start + 1,
        });
    }
    regions
}

fn settings_reason(settings: &Value) -> Option<String> {
    let Some(obj) = settings.as_object() else {
        return Some("Настройки содержат неизвестное или неподдерживаемое значение".to_owned());
    };
    let mut recorded = 0usize;
    for (key, value) in obj {
        if key == "sequence" || key == "measurement_qualification" {
            if !json_ok(value, true) {
                return Some(settings_value_reason(value));
            }
        } else {
            recorded += 1;
            if !json_ok(value, false) {
                return Some(settings_value_reason(value));
            }
        }
    }
    if recorded == 0 {
        Some("В свипе не записаны настройки измерения".to_owned())
    } else {
        None
    }
}

fn settings_value_reason(value: &Value) -> String {
    if value.as_f64().is_some_and(|number| !number.is_finite()) {
        "Настройки содержат неконечное число".to_owned()
    } else {
        "Настройки содержат неизвестное или неподдерживаемое значение".to_owned()
    }
}

fn json_ok(value: &Value, nullable: bool) -> bool {
    match value {
        Value::Null => nullable,
        Value::Bool(_) | Value::String(_) => true,
        Value::Number(number) => number.as_f64().is_some_and(f64::is_finite),
        Value::Array(items) => items.iter().all(|item| json_ok(item, nullable)),
        Value::Object(map) => map.values().all(|item| json_ok(item, nullable)),
    }
}

fn compatibility_reason(item: &PeriodSweepInput<'_>) -> Option<String> {
    if item.session_id.trim().is_empty() || item.session_id != item.session_id.trim() {
        return Some("Оба свипа должны принадлежать выбранному сеансу".to_owned());
    }
    if item.stream_id.trim().is_empty() {
        return Some("Свипы должны принадлежать одному потоку".to_owned());
    }
    if item.frequencies_hz.is_empty() || item.frequencies_hz.len() > MAX_COMPARISON_POINTS {
        return Some(format!(
            "Сравнение поддерживает не более {MAX_COMPARISON_POINTS} точек без усечения"
        ));
    }
    if item.levels.len() != item.frequencies_hz.len()
        || item.levels.iter().any(|level| !level.is_finite())
    {
        return Some("Уровни должны быть конечными и соответствовать частотной сетке".to_owned());
    }
    settings_reason(item.settings)
}

pub(super) fn relative_kernel(
    item: &PeriodSweepInput<'_>,
    window_points: i64,
    margin_db: f64,
) -> Result<KernelSweep, String> {
    if let Some(reason) = compatibility_reason(item) {
        return Err(reason);
    }
    if item.frequencies_hz.len() < 3 {
        return Err("Для адаптивного порога нужны хотя бы 3 точки".to_owned());
    }
    let points = item.levels.len();
    let radius = (window_points / 2) as usize;
    let window = window_points as usize;
    let mut baseline = vec![0.0; points];
    if points >= window {
        for (idx, slot) in baseline.iter_mut().enumerate().take(radius) {
            *slot = median(&item.levels[0..idx + radius + 1]);
        }
        for (idx, slot) in baseline
            .iter_mut()
            .enumerate()
            .take(points - radius)
            .skip(radius)
        {
            *slot = median(&item.levels[idx - radius..idx + radius + 1]);
        }
        for (idx, slot) in baseline.iter_mut().enumerate().skip(points - radius) {
            *slot = median(&item.levels[idx - radius..points]);
        }
    } else {
        for (idx, slot) in baseline.iter_mut().enumerate() {
            let start = idx.saturating_sub(radius);
            let end = (idx + radius + 1).min(points);
            *slot = median(&item.levels[start..end]);
        }
    }
    let threshold: Vec<f64> = baseline.iter().map(|level| level + margin_db).collect();
    let excess: Vec<f64> = item
        .levels
        .iter()
        .zip(&threshold)
        .map(|(level, boundary)| level - boundary)
        .collect();
    if baseline
        .iter()
        .chain(&threshold)
        .chain(&excess)
        .any(|value| !value.is_finite())
    {
        return Err("Производные уровни выходят за конечный числовой диапазон".to_owned());
    }
    let low = exact6(threshold.iter().copied().fold(f64::INFINITY, f64::min));
    let high = exact6(threshold.iter().copied().fold(f64::NEG_INFINITY, f64::max));
    let regions = exceedance_regions(item.frequencies_hz, &excess);
    let settings_key = acquisition_settings_key(item.settings, item.id)
        .map_err(|_| "Некорректные записанные настройки измерения".to_owned())?;
    Ok(KernelSweep {
        low,
        high,
        excess,
        regions,
        settings_key,
    })
}

fn interpolate(frequency: i64, left_hz: i64, left: f64, right_hz: i64, right: f64) -> f64 {
    if frequency == left_hz || left == right {
        return left;
    }
    if frequency == right_hz {
        return right;
    }
    let weight = (frequency - left_hz) as f64 / (right_hz - left_hz) as f64;
    if (left >= 0.0) == (right >= 0.0) {
        left + (right - left) * weight
    } else {
        left * (1.0 - weight) + right * weight
    }
}

pub(super) fn mask_kernel(
    item: &PeriodSweepInput<'_>,
    vertices: &[(i64, f64)],
) -> Result<KernelSweep, String> {
    if let Some(reason) = compatibility_reason(item) {
        return Err(reason);
    }
    if item
        .frequencies_hz
        .iter()
        .any(|hz| !(0..=MAX_FREQUENCY_HZ).contains(hz))
    {
        return Err("Частоты свипа выходят за диапазон безопасных целых Hz".to_owned());
    }
    let first = item.frequencies_hz[0];
    let last = *item.frequencies_hz.last().expect("non-empty grid");
    if first < vertices[0].0 || last > vertices[vertices.len() - 1].0 {
        return Err("Маска должна полностью покрывать частоты свипа без экстраполяции".to_owned());
    }
    let mut threshold = Vec::with_capacity(item.frequencies_hz.len());
    let mut segment = 0usize;
    for &frequency in item.frequencies_hz {
        while segment < vertices.len() - 2 && frequency > vertices[segment + 1].0 {
            segment += 1;
        }
        threshold.push(interpolate(
            frequency,
            vertices[segment].0,
            vertices[segment].1,
            vertices[segment + 1].0,
            vertices[segment + 1].1,
        ));
    }
    let excess: Vec<f64> = item
        .levels
        .iter()
        .zip(&threshold)
        .map(|(level, boundary)| level - boundary)
        .collect();
    if threshold
        .iter()
        .chain(&excess)
        .any(|value| !value.is_finite())
    {
        return Err("Производные уровни выходят за конечный числовой диапазон".to_owned());
    }
    let low = exact6(threshold.iter().copied().fold(f64::INFINITY, f64::min));
    let high = exact6(threshold.iter().copied().fold(f64::NEG_INFINITY, f64::max));
    let regions = exceedance_regions(item.frequencies_hz, &excess);
    let settings_key = acquisition_settings_key(item.settings, item.id)
        .map_err(|_| "Некорректные записанные настройки измерения".to_owned())?;
    Ok(KernelSweep {
        low,
        high,
        excess,
        regions,
        settings_key,
    })
}

#[cfg(test)]
mod tests {
    use super::exact6;

    #[test]
    fn exact6_matches_python_round_on_a_decimal_halfway_boundary() {
        assert_eq!(exact6(80.1234565), 80.123457);
        assert_eq!(exact6(-80.1234565), -80.123457);
        assert_eq!(exact6(1.2000000000000028), 1.2);
    }
}
