//! Per-sweep threshold lines and the regions above them.

use super::request::{INVALID_WINDOW, valid_window};
use super::{MAX_COMPARISON_POINTS, MAX_FREQUENCY_HZ};
use crate::period::{PeriodSweepInput, acquisition_settings_key};
use crate::stats::{Middle, rolling_middle};
use serde_json::Value;
use std::fmt::Write;

const OUT_OF_RANGE: &str = "Производные уровни выходят за конечный числовой диапазон";
const BAD_SETTINGS: &str = "Некорректные записанные настройки измерения";

/// Buffers reused across the sweeps of one period.
#[derive(Default)]
pub(super) struct KernelSweep {
    pub(super) low: f64,
    pub(super) high: f64,
    pub(super) excess: Vec<f64>,
    pub(super) regions: Vec<Region>,
    pub(super) settings_key: String,
    window: Vec<f64>,
}

pub(super) struct Region {
    pub(super) start_index: usize,
    pub(super) end_index: usize,
    pub(super) start_frequency_hz: i64,
    pub(super) end_frequency_hz: i64,
    pub(super) peak_frequency_hz: i64,
    pub(super) peak_excess_db: f64,
    pub(super) points: usize,
}

/// Python `round(value, 6)`.
pub(super) fn exact6(value: f64) -> f64 {
    // Below 1e6 the scaled value is under 2^40, so the multiplication errs by
    // far less than 0.01 and both operands of the division are exact.
    if value.abs() < 1e6 {
        let scaled = value * 1e6;
        let whole = scaled.round();
        if (scaled - whole).abs() < 0.49 {
            return whole / 1e6;
        }
    }
    exact6_slow(value)
}

/// Whether `exact6(value) > best` can hold. `exact6` is monotonic and moves a
/// value by at most half a micro-unit plus the error of the result.
pub(super) fn may_exceed(value: f64, best: f64) -> bool {
    value > best || best - value < 1e-6 + best.abs() * 1e-15
}

fn exact6_slow(value: f64) -> f64 {
    // Python `round(value, 6)` rounds the original float, not `value * 1e6`.
    // The longest output is `f64::MIN`: 309 digits, sign, point and 6 digits.
    let mut text = StackText {
        bytes: [0; 320],
        len: 0,
    };
    write!(text, "{value:.6}")
        .ok()
        .and_then(|()| std::str::from_utf8(&text.bytes[..text.len]).ok())
        .and_then(|text| text.parse().ok())
        .unwrap_or(value)
}

struct StackText {
    bytes: [u8; 320],
    len: usize,
}

impl Write for StackText {
    fn write_str(&mut self, text: &str) -> std::fmt::Result {
        let end = self.len + text.len();
        self.bytes
            .get_mut(self.len..end)
            .ok_or(std::fmt::Error)?
            .copy_from_slice(text.as_bytes());
        self.len = end;
        Ok(())
    }
}

fn median(middle: Middle) -> f64 {
    let Middle { low, high, even } = middle;
    if !even {
        high
    } else if low.abs().max(high.abs()) > f64::MAX / 2.0 {
        low / 2.0 + high / 2.0
    } else {
        (low + high) / 2.0
    }
}

fn exceedance_regions(frequencies: &[i64], excess: &[f64], regions: &mut Vec<Region>) {
    regions.clear();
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

impl KernelSweep {
    fn complete(&mut self, item: &PeriodSweepInput<'_>, low: f64, high: f64) -> Result<(), String> {
        self.low = low;
        self.high = high;
        exceedance_regions(item.frequencies_hz, &self.excess, &mut self.regions);
        self.settings_key = acquisition_settings_key(item.settings, item.id)
            .map_err(|_| BAD_SETTINGS.to_owned())?;
        Ok(())
    }

    pub(super) fn relative(
        &mut self,
        item: &PeriodSweepInput<'_>,
        window_points: i64,
        margin_db: f64,
    ) -> Result<(), String> {
        if !valid_window(window_points) {
            return Err(INVALID_WINDOW.to_owned());
        }
        if let Some(reason) = compatibility_reason(item) {
            return Err(reason);
        }
        if item.frequencies_hz.len() < 3 {
            return Err("Для адаптивного порога нужны хотя бы 3 точки".to_owned());
        }
        let excess = &mut self.excess;
        excess.clear();
        excess.reserve(item.levels.len());
        let (mut low, mut high) = (f64::INFINITY, f64::NEG_INFINITY);
        let mut finite = true;
        rolling_middle(
            item.levels,
            (window_points / 2) as usize,
            &mut self.window,
            |index, middle| {
                let baseline = median(middle);
                let boundary = baseline + margin_db;
                let over = item.levels[index] - boundary;
                finite &= baseline.is_finite() && boundary.is_finite() && over.is_finite();
                low = low.min(boundary);
                high = high.max(boundary);
                excess.push(over);
            },
        );
        if !finite {
            return Err(OUT_OF_RANGE.to_owned());
        }
        self.complete(item, exact6(low), exact6(high))
    }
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

/// The mask line evaluated on the most recent frequency grid.
pub(super) struct MaskLine {
    vertices: Vec<(i64, f64)>,
    grid: Vec<i64>,
    threshold: Vec<f64>,
    low: f64,
    high: f64,
}

impl MaskLine {
    pub(super) fn new(vertices: Vec<(i64, f64)>) -> Self {
        Self {
            vertices,
            grid: Vec::new(),
            threshold: Vec::new(),
            low: 0.0,
            high: 0.0,
        }
    }

    fn follow(&mut self, grid: &[i64]) -> Result<(), String> {
        if self.grid == grid {
            return Ok(());
        }
        if grid.iter().any(|hz| !(0..=MAX_FREQUENCY_HZ).contains(hz)) {
            return Err("Частоты свипа выходят за диапазон безопасных целых Hz".to_owned());
        }
        let vertices = &self.vertices;
        if grid[0] < vertices[0].0 || grid[grid.len() - 1] > vertices[vertices.len() - 1].0 {
            return Err(
                "Маска должна полностью покрывать частоты свипа без экстраполяции".to_owned(),
            );
        }
        self.threshold.clear();
        let mut segment = 0usize;
        for &frequency in grid {
            while segment < vertices.len() - 2 && frequency > vertices[segment + 1].0 {
                segment += 1;
            }
            self.threshold.push(interpolate(
                frequency,
                vertices[segment].0,
                vertices[segment].1,
                vertices[segment + 1].0,
                vertices[segment + 1].1,
            ));
        }
        if self.threshold.iter().any(|value| !value.is_finite()) {
            self.grid.clear();
            return Err(OUT_OF_RANGE.to_owned());
        }
        self.low = exact6(self.threshold.iter().copied().fold(f64::INFINITY, f64::min));
        self.high = exact6(
            self.threshold
                .iter()
                .copied()
                .fold(f64::NEG_INFINITY, f64::max),
        );
        self.grid.clear();
        self.grid.extend_from_slice(grid);
        Ok(())
    }
}

impl KernelSweep {
    pub(super) fn mask(
        &mut self,
        item: &PeriodSweepInput<'_>,
        line: &mut MaskLine,
    ) -> Result<(), String> {
        if let Some(reason) = compatibility_reason(item) {
            return Err(reason);
        }
        line.follow(item.frequencies_hz)?;
        self.excess.clear();
        self.excess.extend(
            item.levels
                .iter()
                .zip(&line.threshold)
                .map(|(level, boundary)| level - boundary),
        );
        if self.excess.iter().any(|value| !value.is_finite()) {
            return Err(OUT_OF_RANGE.to_owned());
        }
        self.complete(item, line.low, line.high)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::stats::testing::{Rng, bits};
    use serde_json::json;

    fn reference_exact6(value: f64) -> f64 {
        format!("{value:.6}").parse().unwrap()
    }

    fn reference_median(values: &[f64]) -> f64 {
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

    fn assert_same(actual: f64, expected: f64, context: f64) {
        assert_eq!(actual.to_bits(), expected.to_bits(), "input {context:e}");
    }

    fn input<'a>(grid: &'a [i64], levels: &'a [f64], settings: &'a Value) -> PeriodSweepInput<'a> {
        PeriodSweepInput {
            id: "sweep",
            session_id: "session",
            stream_id: "stream",
            started_us: 0,
            started_at: "",
            ended_us: 0,
            ended_at: "",
            frequencies_hz: grid,
            levels,
            settings,
            sha256: [0; 32],
        }
    }

    #[test]
    fn exact6_matches_python_round_on_a_decimal_halfway_boundary() {
        assert_eq!(exact6(80.1234565), 80.123457);
        assert_eq!(exact6(-80.1234565), -80.123457);
        assert_eq!(exact6(1.2000000000000028), 1.2);
    }

    #[test]
    fn exact6_matches_formatting_on_special_values() {
        for value in [
            0.0,
            -0.0,
            4e-7,
            -4e-7,
            5e-7,
            -5e-7,
            0.0078125, // exactly halfway: 0.0078125
            -0.0078125,
            f64::from_bits(1),
            f64::MIN_POSITIVE,
            999_999.999_999_5,
            1e6,
            -1e6,
            1e22,
            f64::MAX,
            f64::MIN,
        ] {
            assert_same(exact6(value), reference_exact6(value), value);
            assert_same(exact6_slow(value), reference_exact6(value), value);
        }
    }

    #[test]
    fn exact6_matches_formatting_near_rounding_boundaries() {
        let mut rng = Rng(3);
        for scale in [1e-5, 1e-2, 1.0, 150.0, 1e4, 9.9e5, 1e9] {
            for _ in 0..5_000 {
                let value = (2.0 * rng.unit() - 1.0) * scale;
                assert_same(exact6(value), reference_exact6(value), value);
                let halfway = ((value * 1e6).floor() + 0.5) / 1e6;
                for probe in [halfway.next_down(), halfway, halfway.next_up()] {
                    assert_same(exact6(probe), reference_exact6(probe), probe);
                }
            }
        }
    }

    #[test]
    fn may_exceed_never_rejects_a_larger_rounded_value() {
        let mut rng = Rng(4);
        for scale in [1e-6, 1e-3, 10.0, 1e5, 1e8, 1e12, 1e300] {
            for _ in 0..5_000 {
                let best = reference_exact6(rng.unit() * scale);
                let value = (best + (rng.unit() - 0.5) * 4e-6).max(f64::from_bits(1));
                if reference_exact6(value) > best {
                    assert!(may_exceed(value, best), "{value:e} > {best:e}");
                }
            }
        }
        assert!(!may_exceed(1.0, 2.0));
    }

    #[test]
    fn relative_kernel_matches_per_window_reference() {
        let mut rng = Rng(5);
        let settings = json!({"adapter": "synthetic"});
        let mut kernel = KernelSweep::default();
        for window in (3..=101).step_by(2) {
            let radius = window as usize / 2;
            for len in [3, 8, window as usize, window as usize + 9] {
                for family in 0..4 {
                    let levels = rng.samples(len, family);
                    let grid: Vec<i64> = (0..len as i64).collect();
                    let margin = [0.0, 6.0][rng.below(2)];
                    let baseline: Vec<f64> = (0..len)
                        .map(|i| {
                            reference_median(
                                &levels[i.saturating_sub(radius)..(i + radius + 1).min(len)],
                            )
                        })
                        .collect();
                    let threshold: Vec<f64> = baseline.iter().map(|v| v + margin).collect();
                    let excess: Vec<f64> =
                        levels.iter().zip(&threshold).map(|(l, t)| l - t).collect();
                    let finite = baseline
                        .iter()
                        .chain(&threshold)
                        .chain(&excess)
                        .all(|v| v.is_finite());
                    let result = kernel.relative(&input(&grid, &levels, &settings), window, margin);
                    if !finite {
                        assert_eq!(result, Err(OUT_OF_RANGE.to_owned()));
                        continue;
                    }
                    result.unwrap();
                    assert_eq!(bits(&kernel.excess), bits(&excess));
                    let low = threshold.iter().copied().fold(f64::INFINITY, f64::min);
                    let high = threshold.iter().copied().fold(f64::NEG_INFINITY, f64::max);
                    assert_same(kernel.low, reference_exact6(low), low);
                    assert_same(kernel.high, reference_exact6(high), high);
                }
            }
        }
    }

    #[test]
    fn mask_line_follows_grid_changes_and_survives_refusals() {
        let settings = json!({"adapter": "synthetic"});
        let mut line = MaskLine::new(vec![(0, -100.0), (100, 0.0)]);
        let mut kernel = KernelSweep::default();
        let levels = [0.0, 0.0];
        for (grid, expected) in [
            ([0, 50], Some([100.0, 50.0])),
            ([0, 50], Some([100.0, 50.0])),
            ([50, 100], Some([50.0, 0.0])),
            ([50, 101], None),
            ([-1, 50], None),
            ([50, 100], Some([50.0, 0.0])),
            ([0, 50], Some([100.0, 50.0])),
        ] {
            let result = kernel.mask(&input(&grid, &levels, &settings), &mut line);
            match expected {
                Some(expected) => {
                    result.unwrap();
                    assert_eq!(kernel.excess, expected);
                }
                None => assert!(result.is_err()),
            }
        }
    }
}
