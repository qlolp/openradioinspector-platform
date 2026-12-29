//! Bit-exact ports of the period calculations that read every sweep against a
//! line of its own: `radioinspector.relative_period` and
//! `radioinspector.mask_period`, with the shared count of
//! `radioinspector.exceedance_period`.

use crate::conclusion::{IDENTIFICATION_TEXT, LIMITS};
use crate::journal::{
    decimal_text, frequency_text, hex_lower, is_one, period_bounds, plural, shown,
};
use crate::period::{
    PeriodConditions, PeriodDisclaimer, PeriodSweepInput, acquisition_settings_key,
};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::cmp::Ordering;
use std::collections::{BinaryHeap, HashSet};
use unicode_general_category::{GeneralCategory, get_general_category};
use unicode_normalization::UnicodeNormalization;

pub const RELATIVE_METHOD: &str = "archive_relative_threshold_period";
pub const MASK_METHOD: &str = "archive_spectral_mask_period";
pub const DEFAULT_WINDOW_POINTS: i64 = 21;
pub const DEFAULT_MARGIN_DB: f64 = 6.0;
pub const MAX_KEPT_REGIONS: usize = 1000;
pub const MAX_SHOWN_RUNS: usize = 10;
pub const MAX_SHOWN_BINS: usize = 10;
pub const MAX_SHOWN_REGIONS: usize = 20;
pub const MAX_COMPARISON_POINTS: usize = 16_384;
pub const MAX_FREQUENCY_HZ: i64 = 9_007_199_254_740_991;
pub const MAX_MASK_BYTES: usize = 65_536;
pub const MAX_MASK_VERTICES: usize = 128;
pub const MAX_REFERENCE_NAME_LENGTH: usize = 80;

type PeriodFinish = (
    PeriodConditions,
    Vec<Value>,
    Value,
    Value,
    Option<Value>,
    String,
);

const MASK_FORMAT: &str = "openradioinspector-spectral-mask";
const ORDER: &str = "Свипы периода должны идти в порядке времени начала";
const OWNER: &str = "Свипы периода принадлежат разным сеансам или потокам";
const BOUNDARY: &str = "Граница поступления должна быть целым неотрицательным числом";
const SELECTION_TEXT: &str = "Заключение относится к свипам, записанным в архив к моменту чтения: свипы периода, поступившие позднее, в него не входили.";
const EDGES_TEXT: &str = "Период задан шире записи: {edges} свипов потока в архиве нет, наблюдение в это время не оценивалось.";
const TRACK_TEXT: &str = "От свипа к свипу сигнал не прослеживается: время на частоте и скачки частоты не моделировались, область превышения собирается внутри одного свипа.";
const RELATIVE_NO_SWEEPS: &str = "За период нет свипов: относительный порог не строится";
const MASK_NO_SWEEPS: &str = "За период нет свипов: маска не проверяется";
const RELATIVE_UNFIT: &str = "Свип {sweep} в архиве непригоден для относительного порога: {reason}";
const MASK_UNFIT: &str = "Свип {sweep} в архиве не проверяется по маске: {reason}";
const NOT_MASK: &str =
    "Нужна маска по таблице — артефакт openradioinspector-spectral-mask, разобранный ядром";
const RELATIVE_REFERENCE: &str = "с локальным порогом своего свипа";
const MASK_REFERENCE: &str = "с линией заданной маски";
const BROAD_TEXT: &str = "Локальная медиана следует фону, но не доказывает, что фон — шум: сигнал шириной в окно или больше поднимает её сам и может порога не превысить.";
const EDGE_TEXT: &str = "Окно задаётся в отсчётах, а не в герцах, и у краёв сетки короче: неравномерный шаг сетки не учитывается, а медиана у краёв считается по меньшему числу отсчётов.";
const RELATIVE_SETTINGS: &str = "Настройки свипа различаются внутри {where}: порог считался по уровням, записанным при разных условиях измерения.";
const MASK_SETTINGS: &str = "Настройки свипа различаются внутри {where}: уровни сравнивались с маской при разных условиях измерения.";
const RELATIVE_RUNS: &str = "Сетка частот в периоде менялась: каждый участок считается со своим порогом, отсчёты одной частоты из разных участков не складываются.";
const MASK_RUNS: &str = "Сетка частот в периоде менялась: каждый участок считается со своей линией маски, отсчёты одной частоты из разных участков не складываются.";
const OPERATOR_TEXT: &str = "Маска задана оператором и не является нормативом: превышение её линии — не нарушение и не доказательство помехи.";
const KNOWN_TEXT: &str = "Маска различает частоты, а не владельцев: высокий предел над известной полосой скрывает и сторонний сигнал под ним.";
const CALIBRATION_TEXT: &str = "Пределы маски — абсолютные уровни: они предполагают тот же тракт, антенну и калибровку, при которых маска составлялась.";
const GRID_TEXT: &str = "Линия маски между вершинами интерполируется в dBm и считается на записанных частотах свипа: границы области — координаты соседних отсчётов, а не измеренная полоса сигнала.";

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct RelativeRequest {
    pub stream_id: Option<String>,
    pub from: Option<String>,
    pub from_us: Option<i64>,
    pub until: Option<String>,
    pub until_us: Option<i64>,
    pub window_points: i64,
    pub margin_db: f64,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct MaskRequest {
    pub stream_id: Option<String>,
    pub from: Option<String>,
    pub from_us: Option<i64>,
    pub until: Option<String>,
    pub until_us: Option<i64>,
    pub mask: Value,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct RelativeEnvelope {
    pub source: Value,
    pub window_points: i64,
    pub margin_db: f64,
    pub relative: Value,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct MaskEnvelope {
    pub source: Value,
    pub mask: Value,
    pub period: Value,
}

#[derive(Clone, Copy)]
struct Voice {
    line: &'static str,
    phrase: &'static str,
    under: &'static str,
    rise: &'static str,
    most: &'static str,
    most_period: &'static str,
    regions: &'static str,
    lost: &'static str,
}

const RELATIVE_VOICE: Voice = Voice {
    line: "Порог по свипам участка",
    phrase: "По относительному порогу",
    under: "порога своего свипа",
    rise: "запас",
    most: "наибольший запас",
    most_period: "Наибольший запас за период",
    regions: "Области превышения",
    lost: "сигнал шириной в окно или больше порога не превышает",
};

const MASK_VOICE: Voice = Voice {
    line: "Линия маски в участке",
    phrase: "Выше маски",
    under: "линии маски",
    rise: "превышение",
    most: "наибольшее превышение",
    most_period: "Наибольшее превышение за период",
    regions: "Области выше маски",
    lost: "сигнал под высоким пределом маски остаётся под ней",
};

struct KernelSweep {
    low: f64,
    high: f64,
    excess: Vec<f64>,
    regions: Vec<Region>,
    settings_key: String,
}

#[derive(Clone)]
struct Region {
    start_index: usize,
    end_index: usize,
    start_frequency_hz: i64,
    end_frequency_hz: i64,
    peak_frequency_hz: i64,
    peak_excess_db: f64,
    points: usize,
}

#[derive(Clone, Serialize)]
struct KeptRegion {
    sweep_id: String,
    started_at: String,
    from_hz: i64,
    to_hz: i64,
    offset_from: usize,
    offset_to: usize,
    points: usize,
    peak_hz: i64,
    peak_excess_db: f64,
    run: usize,
    #[serde(skip)]
    ordinal: usize,
}

#[derive(Clone)]
struct RankedRegion(KeptRegion);

impl PartialEq for RankedRegion {
    fn eq(&self, other: &Self) -> bool {
        self.0.points == other.0.points && self.0.ordinal == other.0.ordinal
    }
}

impl Eq for RankedRegion {}

impl PartialOrd for RankedRegion {
    fn partial_cmp(&self, other: &Self) -> Option<Ordering> {
        Some(self.cmp(other))
    }
}

impl Ord for RankedRegion {
    fn cmp(&self, other: &Self) -> Ordering {
        // The heap gives up the narrowest region first and, among equals, the later one.
        other
            .0
            .points
            .cmp(&self.0.points)
            .then(self.0.ordinal.cmp(&other.0.ordinal))
    }
}

struct ActiveRun {
    grid: Vec<i64>,
    started_at: String,
    started_us: i64,
    first_id: String,
    sweeps: usize,
    ended_at: String,
    ended_us: i64,
    last_id: String,
    settings: HashSet<String>,
    low: Option<f64>,
    high: Option<f64>,
    counts: Vec<usize>,
    excess: Vec<Option<f64>>,
    sweep_ids: Vec<String>,
    first_at: Vec<Option<String>>,
    last_at: Vec<Option<String>>,
    exceeding: usize,
    regions: usize,
}

struct Builder {
    first: Option<SweepMeta>,
    last_ended_check: bool,
    max_ended_us: i64,
    max_ended_at: String,
    total: usize,
    record: Sha256,
    runs: Vec<Value>,
    run: Option<ActiveRun>,
    kept: BinaryHeap<RankedRegion>,
    count: usize,
    points: usize,
    peak: Option<KeptRegion>,
    order: Option<(i64, Vec<u8>)>,
}

struct SweepMeta {
    session_id: String,
    stream_id: String,
    started_us: i64,
    started_at: String,
}

fn exact6(value: f64) -> f64 {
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

fn relative_kernel(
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

fn mask_kernel(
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

fn unfit(template: &str, sweep: &str, reason: &str) -> String {
    template
        .replace("{sweep}", &shown(sweep))
        .replace("{reason}", reason)
}

impl ActiveRun {
    fn new(item: &PeriodSweepInput<'_>) -> Self {
        let points = item.frequencies_hz.len();
        Self {
            grid: item.frequencies_hz.to_vec(),
            started_at: item.started_at.to_owned(),
            started_us: item.started_us,
            first_id: item.id.to_owned(),
            sweeps: 0,
            ended_at: String::new(),
            ended_us: 0,
            last_id: String::new(),
            settings: HashSet::new(),
            low: None,
            high: None,
            counts: vec![0; points],
            excess: vec![None; points],
            sweep_ids: vec![String::new(); points],
            first_at: vec![None; points],
            last_at: vec![None; points],
            exceeding: 0,
            regions: 0,
        }
    }

    fn add(&mut self, item: &PeriodSweepInput<'_>, kernel: &KernelSweep) {
        self.low = Some(self.low.map_or(kernel.low, |low| low.min(kernel.low)));
        self.high = Some(self.high.map_or(kernel.high, |high| high.max(kernel.high)));
        if !kernel.regions.is_empty() {
            for region in &kernel.regions {
                for offset in region.start_index..=region.end_index {
                    let excess = exact6(kernel.excess[offset]);
                    self.counts[offset] += 1;
                    if self.excess[offset].is_none_or(|best| excess > best) {
                        self.excess[offset] = Some(excess);
                        self.sweep_ids[offset] = item.id.to_owned();
                    }
                    if self.first_at[offset].is_none() {
                        self.first_at[offset] = Some(item.started_at.to_owned());
                    }
                    self.last_at[offset] = Some(item.started_at.to_owned());
                }
            }
        }
        self.exceeding += kernel
            .regions
            .iter()
            .map(|region| region.points)
            .sum::<usize>();
        self.regions += kernel.regions.len();
        self.settings.insert(kernel.settings_key.clone());
        self.sweeps += 1;
        if self.sweeps == 1 || item.ended_us >= self.ended_us {
            self.ended_us = item.ended_us;
            self.ended_at = item.ended_at.to_owned();
        }
        self.last_id = item.id.to_owned();
    }

    fn result(self) -> Value {
        let mut ranked: Vec<usize> = (0..self.grid.len())
            .filter(|offset| self.counts[*offset] > 0)
            .collect();
        ranked.sort_by(|left, right| {
            self.counts[*right]
                .cmp(&self.counts[*left])
                .then(left.cmp(right))
        });
        let bins: Vec<Value> = ranked
            .iter()
            .map(|offset| {
                json!({
                    "offset": offset,
                    "frequency_hz": self.grid[*offset],
                    "exceeding": self.counts[*offset],
                    "samples": self.sweeps,
                    "max_excess_db": self.excess[*offset],
                    "sweep_id": self.sweep_ids[*offset],
                    "first_at": self.first_at[*offset],
                    "last_at": self.last_at[*offset],
                })
            })
            .collect();
        json!({
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "duration_seconds": (self.ended_us - self.started_us) as f64 / 1_000_000.0,
            "first_sweep_id": self.first_id,
            "last_sweep_id": self.last_id,
            "min_hz": self.grid[0],
            "max_hz": self.grid[self.grid.len() - 1],
            "points": self.grid.len(),
            "sweeps": self.sweeps,
            "settings_variants": self.settings.len(),
            "threshold": {"min_dbm": self.low, "max_dbm": self.high},
            "registered": {
                "exceeding_samples": self.exceeding,
                "samples": self.sweeps * self.grid.len(),
                "bins_with_exceedance": ranked.len(),
                "regions": self.regions,
            },
            "bins": bins,
        })
    }
}

impl Builder {
    fn new() -> Self {
        Self {
            first: None,
            last_ended_check: false,
            max_ended_us: 0,
            max_ended_at: String::new(),
            total: 0,
            record: Sha256::new(),
            runs: Vec::new(),
            run: None,
            kept: BinaryHeap::new(),
            count: 0,
            points: 0,
            peak: None,
            order: None,
        }
    }

    fn close(&mut self) {
        if let Some(run) = self.run.take() {
            self.runs.push(run.result());
        }
    }

    fn keep(&mut self, item: &PeriodSweepInput<'_>, kernel: &KernelSweep, run: usize) {
        for region in &kernel.regions {
            self.count += 1;
            let entry = KeptRegion {
                sweep_id: item.id.to_owned(),
                started_at: item.started_at.to_owned(),
                from_hz: region.start_frequency_hz,
                to_hz: region.end_frequency_hz,
                offset_from: region.start_index,
                offset_to: region.end_index,
                points: region.points,
                peak_hz: region.peak_frequency_hz,
                peak_excess_db: exact6(region.peak_excess_db),
                run,
                ordinal: self.count,
            };
            self.points += entry.points;
            if self
                .peak
                .as_ref()
                .is_none_or(|peak| entry.peak_excess_db > peak.peak_excess_db)
            {
                self.peak = Some(entry.clone());
            }
            self.kept.push(RankedRegion(entry));
            if self.kept.len() > MAX_KEPT_REGIONS {
                self.kept.pop();
            }
        }
    }

    fn add(
        &mut self,
        item: &PeriodSweepInput<'_>,
        kernel: Result<KernelSweep, String>,
        unfit_template: &str,
    ) -> Result<(), String> {
        let order = (item.started_us, item.id.as_bytes().to_vec());
        if self
            .order
            .as_ref()
            .is_some_and(|previous| order <= *previous)
        {
            return Err(ORDER.to_owned());
        }
        if let Some(first) = &self.first {
            if item.session_id != first.session_id || item.stream_id != first.stream_id {
                return Err(OWNER.to_owned());
            }
            if item.ended_us >= self.max_ended_us {
                self.max_ended_us = item.ended_us;
                self.max_ended_at = item.ended_at.to_owned();
            }
        } else {
            self.first = Some(SweepMeta {
                session_id: item.session_id.to_owned(),
                stream_id: item.stream_id.to_owned(),
                started_us: item.started_us,
                started_at: item.started_at.to_owned(),
            });
            self.max_ended_us = item.ended_us;
            self.max_ended_at = item.ended_at.to_owned();
        }
        let grid_changed = self
            .run
            .as_ref()
            .is_none_or(|run| run.grid.as_slice() != item.frequencies_hz);
        if grid_changed {
            self.close();
            self.run = Some(ActiveRun::new(item));
        }
        let kernel = kernel.map_err(|reason| unfit(unfit_template, item.id, &reason))?;
        let run_number = self.runs.len() + 1;
        self.run.as_mut().expect("active run").add(item, &kernel);
        if !kernel.regions.is_empty() {
            self.keep(item, &kernel, run_number);
        }
        self.order = Some(order);
        self.record.update(item.sha256);
        self.total += 1;
        self.last_ended_check = true;
        Ok(())
    }

    fn finish(
        mut self,
        start: Option<&str>,
        until: Option<&str>,
        boundary: u64,
        no_sweeps: &str,
    ) -> Result<PeriodFinish, String> {
        self.close();
        let Some(first) = self.first else {
            return Err(no_sweeps.to_owned());
        };
        if boundary > i64::MAX as u64 {
            return Err(BOUNDARY.to_owned());
        }
        let (begin, end) = period_bounds(start, until)?;
        let duration_seconds = (self.max_ended_us - first.started_us) as f64 / 1_000_000.0;
        let before_seconds = begin
            .as_ref()
            .map(|(us, _)| (first.started_us - us).max(0) as f64 / 1_000_000.0);
        let after_seconds = end
            .as_ref()
            .map(|(us, _)| (us - self.max_ended_us).max(0) as f64 / 1_000_000.0);
        let conditions = PeriodConditions {
            session_id: first.session_id,
            stream_id: first.stream_id,
            from: begin.map(|(_, text)| text),
            until: end.map(|(_, text)| text),
            started_at: first.started_at,
            ended_at: self.max_ended_at,
            duration_seconds,
            before_seconds,
            after_seconds,
            sweeps: self.total,
            runs: self.runs.len(),
            boundary,
        };
        let exceeding: usize = self
            .runs
            .iter()
            .map(|run| run["registered"]["exceeding_samples"].as_u64().unwrap_or(0) as usize)
            .sum();
        let samples: usize = self
            .runs
            .iter()
            .map(|run| run["registered"]["samples"].as_u64().unwrap_or(0) as usize)
            .sum();
        let bins: usize = self
            .runs
            .iter()
            .map(|run| {
                run["registered"]["bins_with_exceedance"]
                    .as_u64()
                    .unwrap_or(0) as usize
            })
            .sum();
        let registered = json!({
            "exceeding_samples": exceeding,
            "samples": samples,
            "bins_with_exceedance": bins,
            "regions": self.count,
            "region_points": self.points,
        });
        let mut kept: Vec<KeptRegion> = self.kept.into_iter().map(|entry| entry.0).collect();
        kept.sort_by(|left, right| {
            right
                .points
                .cmp(&left.points)
                .then(left.ordinal.cmp(&right.ordinal))
        });
        let regions = json!({
            "count": self.count,
            "kept": kept.len(),
            "list": kept,
        });
        let peak = self
            .peak
            .map(|entry| serde_json::to_value(entry).expect("peak"));
        let record = hex_lower(&self.record.finalize());
        let _ = self.last_ended_check;
        Ok((conditions, self.runs, registered, regions, peak, record))
    }
}

fn probability_text(reference: &str) -> String {
    format!(
        "Вероятность обнаружения не оценивалась: расчёт сравнивает записанные уровни {reference} и не моделирует приёмник, отношение сигнал/шум и детектор."
    )
}

fn level_limits(reference: &str) -> Vec<PeriodDisclaimer> {
    LIMITS
        .iter()
        .filter(|(code, _)| *code != "one_frequency")
        .map(|(code, text)| PeriodDisclaimer {
            code: (*code).to_owned(),
            text: if *code == "probability" {
                probability_text(reference)
            } else {
                (*text).to_owned()
            },
        })
        .collect()
}

fn edges(before: Option<f64>, after: Option<f64>) -> String {
    let mut ends = Vec::new();
    if before.is_some_and(|value| value > 0.0) {
        ends.push(format!(
            "до первого свипа {} с",
            decimal_text(before.unwrap_or(0.0))
        ));
    }
    if after.is_some_and(|value| value > 0.0) {
        ends.push(format!(
            "после последнего {} с",
            decimal_text(after.unwrap_or(0.0))
        ));
    }
    ends.join(" и ")
}

fn varied_where(runs: &[Value]) -> Option<String> {
    let varied: Vec<usize> = runs
        .iter()
        .enumerate()
        .filter(|(_, run)| run["settings_variants"].as_u64().unwrap_or(0) > 1)
        .map(|(index, _)| index + 1)
        .collect();
    if varied.is_empty() {
        return None;
    }
    if varied.len() <= 3 {
        Some(
            varied
                .iter()
                .map(|number| format!("участка {number}"))
                .collect::<Vec<_>>()
                .join(" и "),
        )
    } else {
        Some(plural(varied.len(), "участка", "участков", "участков"))
    }
}

fn period_limits(
    conditions: &PeriodConditions,
    runs: &[Value],
    registered: &Value,
    reference: &str,
    extra: &[(&str, &str)],
    settings_text: &str,
    runs_text: &str,
) -> Vec<PeriodDisclaimer> {
    let mut limits = vec![PeriodDisclaimer {
        code: "selection".to_owned(),
        text: SELECTION_TEXT.to_owned(),
    }];
    limits.extend(level_limits(reference));
    limits.extend(extra.iter().map(|(code, text)| PeriodDisclaimer {
        code: (*code).to_owned(),
        text: (*text).to_owned(),
    }));
    if registered["exceeding_samples"].as_u64().unwrap_or(0) > 0 {
        limits.push(PeriodDisclaimer {
            code: "identification".to_owned(),
            text: IDENTIFICATION_TEXT.to_owned(),
        });
    }
    if let Some(where_text) = varied_where(runs) {
        limits.push(PeriodDisclaimer {
            code: "different_settings".to_owned(),
            text: settings_text.replace("{where}", &where_text),
        });
    }
    if conditions.before_seconds.is_some_and(|value| value > 0.0)
        || conditions.after_seconds.is_some_and(|value| value > 0.0)
    {
        limits.push(PeriodDisclaimer {
            code: "period_edges".to_owned(),
            text: EDGES_TEXT.replace(
                "{edges}",
                &edges(conditions.before_seconds, conditions.after_seconds),
            ),
        });
    }
    if runs.len() > 1 {
        limits.push(PeriodDisclaimer {
            code: "several_runs".to_owned(),
            text: runs_text.to_owned(),
        });
    }
    limits
}

fn period_text(conditions: &PeriodConditions) -> String {
    match (&conditions.from, &conditions.until) {
        (Some(start), Some(until)) => format!("Период задан с {start} по {until}."),
        (Some(start), None) => format!("Период задан с {start}, конец не ограничен."),
        (None, Some(until)) => format!("Период задан до {until}, начало не ограничено."),
        (None, None) => {
            "Период не ограничен: входят все свипы потока, записанные в архив.".to_owned()
        }
    }
}

fn conditions_text(conditions: &PeriodConditions, tail: &str) -> String {
    format!(
        "Условия. Сеанс {}, поток {}. {} Свипы записаны с {} по {}, {} с: {} в {} с постоянной сеткой частот; учтены свипы, поступившие в архив с порядковым номером не больше {}. {tail}",
        shown(&conditions.session_id),
        shown(&conditions.stream_id),
        period_text(conditions),
        conditions.started_at,
        conditions.ended_at,
        decimal_text(conditions.duration_seconds),
        plural(conditions.sweeps, "свип", "свипа", "свипов"),
        plural(conditions.runs, "участке", "участках", "участках"),
        conditions.boundary,
    )
}

fn span(entry: &Value) -> String {
    if entry["points"].as_u64().unwrap_or(0) > 1 {
        format!(
            "с {} по {}",
            frequency_text(entry["from_hz"].as_i64().unwrap_or(0)),
            frequency_text(entry["to_hz"].as_i64().unwrap_or(0))
        )
    } else {
        frequency_text(entry["from_hz"].as_i64().unwrap_or(0))
    }
}

fn render_period(
    result: &Value,
    voice: Voice,
    title: &str,
    description: &str,
    conditions: &str,
) -> String {
    let runs = result["runs"].as_array().cloned().unwrap_or_default();
    let hidden = runs.len().saturating_sub(MAX_SHOWN_RUNS);
    let mut lines = vec![
        title.to_owned(),
        String::new(),
        description.to_owned(),
        String::new(),
        conditions.to_owned(),
        String::new(),
    ];
    for (number, run) in runs.iter().take(MAX_SHOWN_RUNS).enumerate() {
        lines.extend(run_lines(number + 1, run, voice));
        lines.push(String::new());
    }
    if hidden > 0 {
        lines.push(format!(
            "Ещё {} не показаны; их данные — в артефакте (--json).",
            plural(hidden, "участок", "участка", "участков")
        ));
        lines.push(String::new());
    }
    lines.extend(regions_lines(result, voice));
    lines.push(total_text(result, voice));
    lines.push(String::new());
    lines.push("Что этим не доказано.".to_owned());
    if let Some(limits) = result["not_established"].as_array() {
        for entry in limits {
            lines.push(format!("- {}", entry["text"].as_str().unwrap_or("")));
        }
    }
    lines.push(String::new());
    lines.join("\n")
}

fn run_lines(number: usize, run: &Value, voice: Voice) -> Vec<String> {
    let variants = run["settings_variants"].as_u64().unwrap_or(0) as usize;
    let settings = if variants == 1 {
        "одинаковы в участке".to_owned()
    } else {
        format!(
            "различаются: {}",
            plural(
                variants,
                "различный набор",
                "различных набора",
                "различных наборов"
            )
        )
    };
    let low = run["threshold"]["min_dbm"].as_f64().unwrap_or(0.0);
    let high = run["threshold"]["max_dbm"].as_f64().unwrap_or(0.0);
    let line = if low == high {
        format!("{} dBm", decimal_text(low))
    } else {
        format!("от {} до {} dBm", decimal_text(low), decimal_text(high))
    };
    let head = format!(
        "Участок {number}: с {} по {}, {} с; диапазон {}–{}, {}, {}; настройки свипа {settings}. {} — {line}.",
        run["started_at"].as_str().unwrap_or(""),
        run["ended_at"].as_str().unwrap_or(""),
        decimal_text(run["duration_seconds"].as_f64().unwrap_or(0.0)),
        frequency_text(run["min_hz"].as_i64().unwrap_or(0)),
        frequency_text(run["max_hz"].as_i64().unwrap_or(0)),
        plural(
            run["points"].as_u64().unwrap_or(0) as usize,
            "частотный отсчёт",
            "частотных отсчёта",
            "частотных отсчётов"
        ),
        plural(
            run["sweeps"].as_u64().unwrap_or(0) as usize,
            "свип",
            "свипа",
            "свипов"
        ),
        voice.line,
    );
    let exceeding = run["registered"]["exceeding_samples"].as_u64().unwrap_or(0) as usize;
    let total = run["registered"]["samples"].as_u64().unwrap_or(0) as usize;
    let scale = format!(
        "{} × {}",
        plural(
            run["sweeps"].as_u64().unwrap_or(0) as usize,
            "свип",
            "свипа",
            "свипов"
        ),
        plural(
            run["points"].as_u64().unwrap_or(0) as usize,
            "частотный отсчёт",
            "частотных отсчёта",
            "частотных отсчётов"
        ),
    );
    if exceeding == 0 {
        return vec![
            head,
            format!(
                "{} превышений не зарегистрировано: все {} ({scale}) не выше {}. Это не означает отсутствия устройств.",
                voice.phrase,
                plural(total, "отсчёт", "отсчёта", "отсчётов"),
                voice.under,
            ),
        ];
    }
    let bins = run["bins"].as_array().cloned().unwrap_or_default();
    let listed = bins
        .iter()
        .take(MAX_SHOWN_BINS)
        .map(|entry| {
            format!(
                "{} — {} из {} ({} {} dB)",
                frequency_text(entry["frequency_hz"].as_i64().unwrap_or(0)),
                entry["exceeding"].as_u64().unwrap_or(0),
                entry["samples"].as_u64().unwrap_or(0),
                voice.most,
                decimal_text(entry["max_excess_db"].as_f64().unwrap_or(0.0)),
            )
        })
        .collect::<Vec<_>>()
        .join("; ");
    let places = run["registered"]["bins_with_exceedance"]
        .as_u64()
        .unwrap_or(0) as usize;
    let more = if places > MAX_SHOWN_BINS {
        "; полный список — в артефакте (--json)"
    } else {
        ""
    };
    vec![
        head,
        format!(
            "{} {} {} из {total} ({scale}) — в {} из {}, {}: {listed}{more}.",
            voice.phrase,
            if is_one(exceeding) {
                "зарегистрирован"
            } else {
                "зарегистрировано"
            },
            plural(exceeding, "отсчёт", "отсчёта", "отсчётов"),
            plural(
                places,
                "частотном отсчёте",
                "частотных отсчётах",
                "частотных отсчётах"
            ),
            run["points"].as_u64().unwrap_or(0),
            plural(
                run["registered"]["regions"].as_u64().unwrap_or(0) as usize,
                "область",
                "области",
                "областей"
            ),
        ),
    ]
}

fn regions_lines(result: &Value, voice: Voice) -> Vec<String> {
    let count = result["regions"]["count"].as_u64().unwrap_or(0) as usize;
    if count == 0 {
        return Vec::new();
    }
    let listed = result["regions"]["list"]
        .as_array()
        .cloned()
        .unwrap_or_default();
    let shown_regions = listed.iter().take(MAX_SHOWN_REGIONS);
    let mut lines = vec![format!(
        "{} ({}, {}), широкими первыми.",
        voice.regions,
        plural(count, "область", "области", "областей"),
        plural(
            result["registered"]["region_points"].as_u64().unwrap_or(0) as usize,
            "отсчёт",
            "отсчёта",
            "отсчётов"
        ),
    )];
    for entry in shown_regions {
        if entry["points"].as_u64().unwrap_or(0) == 1 {
            lines.push(format!(
                "- свип {}, участок {}: {}, 1 частотный отсчёт, {} {} dB.",
                shown(entry["sweep_id"].as_str().unwrap_or("")),
                entry["run"].as_u64().unwrap_or(0),
                span(entry),
                voice.rise,
                decimal_text(entry["peak_excess_db"].as_f64().unwrap_or(0.0)),
            ));
        } else {
            lines.push(format!(
                "- свип {}, участок {}: {}, {}, {} {} dB на частоте {}.",
                shown(entry["sweep_id"].as_str().unwrap_or("")),
                entry["run"].as_u64().unwrap_or(0),
                span(entry),
                plural(
                    entry["points"].as_u64().unwrap_or(0) as usize,
                    "частотный отсчёт",
                    "частотных отсчёта",
                    "частотных отсчётов"
                ),
                voice.most,
                decimal_text(entry["peak_excess_db"].as_f64().unwrap_or(0.0)),
                frequency_text(entry["peak_hz"].as_i64().unwrap_or(0)),
            ));
        }
    }
    if count > listed.len().min(MAX_SHOWN_REGIONS) {
        let kept = result["regions"]["kept"].as_u64().unwrap_or(0) as usize;
        lines.push(format!(
            "Ещё {} не показаны; в артефакте (--json) — {} широких.",
            plural(
                count - listed.len().min(MAX_SHOWN_REGIONS),
                "область",
                "области",
                "областей"
            ),
            plural(kept, "область", "области", "областей"),
        ));
    }
    lines.push(String::new());
    lines
}

fn total_text(result: &Value, voice: Voice) -> String {
    let exceeding = result["registered"]["exceeding_samples"]
        .as_u64()
        .unwrap_or(0) as usize;
    let total = result["registered"]["samples"].as_u64().unwrap_or(0) as usize;
    let places: usize = result["runs"]
        .as_array()
        .map(|runs| {
            runs.iter()
                .map(|run| run["points"].as_u64().unwrap_or(0) as usize)
                .sum()
        })
        .unwrap_or(0);
    if exceeding == 0 {
        return format!(
            "Зарегистрированное за период. {} превышений не зарегистрировано: все {} не выше {}. Это не означает отсутствия устройств: {}.",
            voice.phrase,
            plural(total, "отсчёт", "отсчёта", "отсчётов"),
            voice.under,
            voice.lost,
        );
    }
    let peak = &result["peak"];
    let band = if peak["points"].as_u64().unwrap_or(0) > 1 {
        format!(" ({})", span(peak))
    } else {
        String::new()
    };
    format!(
        "Зарегистрированное за период. {} {} {} из {total} — в {} из {places}, {}. {}: {} dB в свипе {} на частоте {}{band}, участок {}.",
        voice.phrase,
        if is_one(exceeding) {
            "зарегистрирован"
        } else {
            "зарегистрировано"
        },
        plural(exceeding, "отсчёт", "отсчёта", "отсчётов"),
        plural(
            result["registered"]["bins_with_exceedance"]
                .as_u64()
                .unwrap_or(0) as usize,
            "частотном отсчёте",
            "частотных отсчётах",
            "частотных отсчётах"
        ),
        plural(
            result["registered"]["regions"].as_u64().unwrap_or(0) as usize,
            "область",
            "области",
            "областей"
        ),
        voice.most_period,
        decimal_text(peak["peak_excess_db"].as_f64().unwrap_or(0.0)),
        shown(peak["sweep_id"].as_str().unwrap_or("")),
        frequency_text(peak["peak_hz"].as_i64().unwrap_or(0)),
        peak["run"].as_u64().unwrap_or(0),
    )
}

fn optional_stream(payload: &serde_json::Map<String, Value>) -> Result<Option<String>, String> {
    match payload.get("stream_id") {
        None | Some(Value::Null) => Ok(None),
        Some(Value::String(stream))
            if !stream.trim().is_empty() && stream.chars().count() <= 128 =>
        {
            Ok(Some(stream.clone()))
        }
        _ => Err("stream_id должен быть непустой строкой до 128 символов или null".to_owned()),
    }
}

fn optional_bound<'a>(
    payload: &'a serde_json::Map<String, Value>,
    key: &str,
    message: &str,
) -> Result<Option<&'a str>, String> {
    match payload.get(key) {
        None | Some(Value::Null) => Ok(None),
        Some(Value::String(text)) => Ok(Some(text.as_str())),
        _ => Err(message.to_owned()),
    }
}

pub fn validate_threshold_parameters(
    window_points: &Value,
    margin_db: &Value,
) -> Result<(i64, f64), String> {
    let window = match window_points {
        Value::Number(number)
            if number.as_i64().is_some()
                && number.as_f64() == number.as_i64().map(|v| v as f64) =>
        {
            number.as_i64().unwrap_or(0)
        }
        _ => return Err("window_points должен быть нечётным целым от 3 до 101".to_owned()),
    };
    if !(3..=101).contains(&window) || window % 2 != 1 {
        return Err("window_points должен быть нечётным целым от 3 до 101".to_owned());
    }
    if margin_db.is_boolean() {
        return Err("margin_db должен быть конечным числом от 0 до 120 dB".to_owned());
    }
    let Some(margin) = margin_db
        .as_f64()
        .filter(|value| value.is_finite() && (0.0..=120.0).contains(value))
    else {
        return Err("margin_db должен быть конечным числом от 0 до 120 dB".to_owned());
    };
    Ok((window, margin))
}

pub fn validate_relative_request(payload: &Value) -> Result<RelativeRequest, String> {
    let Some(obj) = payload.as_object() else {
        return Err("Некорректный запрос относительного порога за период".to_owned());
    };
    if obj.keys().any(|key| {
        !matches!(
            key.as_str(),
            "stream_id" | "from" | "until" | "window_points" | "margin_db"
        )
    }) {
        return Err(
            "Запрос относительного порога за период принимает необязательные stream_id, from, until, window_points, margin_db"
                .to_owned(),
        );
    }
    let window = obj
        .get("window_points")
        .cloned()
        .unwrap_or(json!(DEFAULT_WINDOW_POINTS));
    let margin = obj
        .get("margin_db")
        .cloned()
        .unwrap_or(json!(DEFAULT_MARGIN_DB));
    let (window_points, margin_db) = validate_threshold_parameters(&window, &margin)?;
    let stream_id = optional_stream(obj)?;
    let raw_from = optional_bound(obj, "from", "время начала периода должно быть ISO-строкой")?;
    let raw_until = optional_bound(obj, "until", "время конца периода должно быть ISO-строкой")?;
    let (begin, end) = period_bounds(raw_from, raw_until)?;
    Ok(RelativeRequest {
        stream_id,
        from: begin.as_ref().map(|(_, text)| text.clone()),
        from_us: begin.map(|(us, _)| us),
        until: end.as_ref().map(|(_, text)| text.clone()),
        until_us: end.map(|(us, _)| us),
        window_points,
        margin_db,
    })
}

pub fn validate_mask_request(payload: &Value) -> Result<MaskRequest, String> {
    let Some(obj) = payload.as_object() else {
        return Err("Некорректный запрос маски за период".to_owned());
    };
    if !obj.contains_key("mask")
        || obj
            .keys()
            .any(|key| !matches!(key.as_str(), "stream_id" | "from" | "until" | "mask"))
    {
        return Err(
            "Запрос маски за период принимает mask и необязательные stream_id, from, until"
                .to_owned(),
        );
    }
    let mask = checked_mask(&obj["mask"])?;
    let stream_id = optional_stream(obj)?;
    let raw_from = optional_bound(obj, "from", "время начала периода должно быть ISO-строкой")?;
    let raw_until = optional_bound(obj, "until", "время конца периода должно быть ISO-строкой")?;
    let (begin, end) = period_bounds(raw_from, raw_until)?;
    Ok(MaskRequest {
        stream_id,
        from: begin.as_ref().map(|(_, text)| text.clone()),
        from_us: begin.map(|(us, _)| us),
        until: end.as_ref().map(|(_, text)| text.clone()),
        until_us: end.map(|(us, _)| us),
        mask,
    })
}

fn category_c(ch: char) -> bool {
    matches!(
        get_general_category(ch),
        GeneralCategory::Control
            | GeneralCategory::Format
            | GeneralCategory::Surrogate
            | GeneralCategory::PrivateUse
            | GeneralCategory::Unassigned
    )
}

fn normalize_mask_name(value: &Value) -> Result<String, String> {
    let Some(name) = value.as_str() else {
        return Err("Имя эталона должно быть строкой".to_owned());
    };
    let normalized: String = name.nfc().collect();
    if normalized.chars().any(category_c) {
        return Err("Имя эталона не должно содержать управляющие символы Unicode".to_owned());
    }
    let trimmed = normalized.trim().to_owned();
    let length = trimmed.chars().count();
    if !(1..=MAX_REFERENCE_NAME_LENGTH).contains(&length) {
        return Err(format!(
            "Имя эталона должно содержать 1–{MAX_REFERENCE_NAME_LENGTH} символов"
        ));
    }
    Ok(trimmed)
}

fn json_number(value: &Value) -> Option<f64> {
    if value.is_boolean() {
        return None;
    }
    value.as_f64().filter(|number| number.is_finite())
}

pub fn parse_spectral_mask(mask: &Value) -> Result<Value, String> {
    let Some(obj) = mask.as_object() else {
        return Err("Некорректные поля спектральной маски".to_owned());
    };
    let fields = [
        "format",
        "format_version",
        "name",
        "frequency_unit",
        "level_unit",
        "interpolation",
        "vertices",
    ];
    if obj.len() != fields.len() || fields.iter().any(|field| !obj.contains_key(*field)) {
        return Err("Некорректные поля спектральной маски".to_owned());
    }
    if obj["format"].as_str() != Some(MASK_FORMAT) || obj["format_version"].as_i64() != Some(1) {
        return Err("Неподдерживаемый формат или версия спектральной маски".to_owned());
    }
    if obj["frequency_unit"].as_str() != Some("Hz")
        || obj["level_unit"].as_str() != Some("dBm")
        || obj["interpolation"].as_str() != Some("linear_dbm")
    {
        return Err("Маска требует Hz, dBm и linear_dbm".to_owned());
    }
    let name = normalize_mask_name(&obj["name"])?;
    let Some(vertices) = obj["vertices"].as_array() else {
        return Err(format!(
            "Маска должна содержать от 2 до {MAX_MASK_VERTICES} вершин"
        ));
    };
    if !(2..=MAX_MASK_VERTICES).contains(&vertices.len()) {
        return Err(format!(
            "Маска должна содержать от 2 до {MAX_MASK_VERTICES} вершин"
        ));
    }
    let mut canonical = Vec::with_capacity(vertices.len());
    let mut previous = -1i64;
    for vertex in vertices {
        let Some(vertex) = vertex.as_object() else {
            return Err("Вершина требует только frequency_hz и limit_dbm".to_owned());
        };
        if vertex.len() != 2
            || !vertex.contains_key("frequency_hz")
            || !vertex.contains_key("limit_dbm")
        {
            return Err("Вершина требует только frequency_hz и limit_dbm".to_owned());
        }
        let Some(frequency) = vertex["frequency_hz"].as_i64() else {
            return Err(
                "Частоты вершин должны строго возрастать в диапазоне безопасных целых Hz"
                    .to_owned(),
            );
        };
        if !(previous < frequency && frequency <= MAX_FREQUENCY_HZ) || frequency < 0 {
            return Err(
                "Частоты вершин должны строго возрастать в диапазоне безопасных целых Hz"
                    .to_owned(),
            );
        }
        let Some(level) = json_number(&vertex["limit_dbm"]) else {
            return Err("limit_dbm должен быть конечным числом".to_owned());
        };
        canonical.push(json!({"frequency_hz": frequency, "limit_dbm": level}));
        previous = frequency;
    }
    let parsed = json!({
        "format": MASK_FORMAT,
        "format_version": 1,
        "name": name,
        "frequency_unit": "Hz",
        "level_unit": "dBm",
        "interpolation": "linear_dbm",
        "vertices": canonical,
    });
    if mask_text(&parsed)?.len() > MAX_MASK_BYTES {
        return Err(format!(
            "Маска должна занимать не более {MAX_MASK_BYTES} байт UTF-8"
        ));
    }
    Ok(parsed)
}

pub fn checked_mask(mask: &Value) -> Result<Value, String> {
    // Python checked_mask dumps the document, then parses it with the core.
    // A document the core refuses keeps the words of the core.
    let text = mask_text(mask).map_err(|_| NOT_MASK.to_owned())?;
    if text.len() > MAX_MASK_BYTES {
        return Err(format!(
            "Маска должна занимать не более {MAX_MASK_BYTES} байт UTF-8"
        ));
    }
    parse_spectral_mask(mask)
}

fn write_utf8_json_string(text: &str, out: &mut String) {
    out.push('"');
    for ch in text.chars() {
        match ch {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\u{08}' => out.push_str("\\b"),
            '\u{0c}' => out.push_str("\\f"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if (c as u32) < 0x20 => {
                out.push_str(&format!("\\u{:04x}", c as u32));
            }
            c => out.push(c),
        }
    }
    out.push('"');
}

fn compact_json(value: &Value, out: &mut String) -> Result<(), String> {
    match value {
        Value::Null => out.push_str("null"),
        Value::Bool(flag) => out.push_str(if *flag { "true" } else { "false" }),
        Value::String(text) => write_utf8_json_string(text, out),
        Value::Number(_) => {
            let spelled = crate::python_canonical_json(value).map_err(|_| NOT_MASK.to_owned())?;
            out.push_str(&spelled);
        }
        Value::Array(items) => {
            out.push('[');
            for (index, item) in items.iter().enumerate() {
                if index > 0 {
                    out.push(',');
                }
                compact_json(item, out)?;
            }
            out.push(']');
        }
        Value::Object(map) => {
            let mut keys: Vec<&String> = map.keys().collect();
            keys.sort();
            out.push('{');
            for (index, key) in keys.iter().enumerate() {
                if index > 0 {
                    out.push(',');
                }
                out.push_str(&serde_json::to_string(key).map_err(|_| NOT_MASK.to_owned())?);
                out.push(':');
                compact_json(&map[*key], out)?;
            }
            out.push('}');
        }
    }
    Ok(())
}

pub fn mask_text(mask: &Value) -> Result<String, String> {
    let mut out = String::new();
    compact_json(mask, &mut out)?;
    Ok(out)
}

pub fn mask_digest(mask: &Value) -> Result<String, String> {
    let checked = checked_mask(mask)?;
    let text = mask_text(&checked)?;
    Ok(hex_lower(&Sha256::digest(text.as_bytes())))
}

fn mask_vertices(mask: &Value) -> Vec<(i64, f64)> {
    mask["vertices"]
        .as_array()
        .into_iter()
        .flatten()
        .map(|vertex| {
            (
                vertex["frequency_hz"].as_i64().unwrap_or(0),
                vertex["limit_dbm"].as_f64().unwrap_or(0.0),
            )
        })
        .collect()
}

pub struct RelativeBuilder {
    window_points: i64,
    margin_db: f64,
    inner: Builder,
}

impl RelativeBuilder {
    pub fn new(window_points: i64, margin_db: f64) -> Self {
        Self {
            window_points,
            margin_db,
            inner: Builder::new(),
        }
    }

    pub fn add(&mut self, item: &PeriodSweepInput<'_>) -> Result<(), String> {
        let kernel = relative_kernel(item, self.window_points, self.margin_db);
        self.inner.add(item, kernel, RELATIVE_UNFIT)
    }

    pub fn finish(
        self,
        start: Option<&str>,
        until: Option<&str>,
        boundary: u64,
        window_points: i64,
        margin_db: f64,
    ) -> Result<RelativeEnvelope, String> {
        let (conditions, runs, registered, regions, peak, record) =
            self.inner
                .finish(start, until, boundary, RELATIVE_NO_SWEEPS)?;
        let limits = period_limits(
            &conditions,
            &runs,
            &registered,
            RELATIVE_REFERENCE,
            &[
                ("broad", BROAD_TEXT),
                ("edges", EDGE_TEXT),
                ("tracking", TRACK_TEXT),
            ],
            RELATIVE_SETTINGS,
            RELATIVE_RUNS,
        );
        let source = json!({
            "session_id": conditions.session_id,
            "stream_id": conditions.stream_id,
            "from": conditions.from,
            "until": conditions.until,
            "boundary": boundary,
            "sweeps": conditions.sweeps,
            "record_sha256": record,
        });
        let relative = json!({
            "method": RELATIVE_METHOD,
            "source": source,
            "parameters": {
                "method": "rolling_median",
                "window_points": window_points,
                "margin_db": margin_db,
                "edge_policy": "clip",
                "comparison": "strictly_greater",
            },
            "conditions": conditions,
            "runs": runs,
            "registered": registered,
            "regions": regions,
            "peak": peak,
            "not_established": limits,
        });
        Ok(RelativeEnvelope {
            source,
            window_points,
            margin_db,
            relative,
        })
    }
}

pub struct MaskBuilder {
    mask: Value,
    vertices: Vec<(i64, f64)>,
    inner: Builder,
}

impl MaskBuilder {
    pub fn new(mask: Value) -> Result<Self, String> {
        let checked = checked_mask(&mask)?;
        let vertices = mask_vertices(&checked);
        Ok(Self {
            mask: checked,
            vertices,
            inner: Builder::new(),
        })
    }

    pub fn add(&mut self, item: &PeriodSweepInput<'_>) -> Result<(), String> {
        let kernel = mask_kernel(item, &self.vertices);
        self.inner.add(item, kernel, MASK_UNFIT)
    }

    pub fn finish(
        self,
        start: Option<&str>,
        until: Option<&str>,
        boundary: u64,
    ) -> Result<MaskEnvelope, String> {
        let (conditions, runs, registered, regions, peak, record) =
            self.inner.finish(start, until, boundary, MASK_NO_SWEEPS)?;
        let limits = period_limits(
            &conditions,
            &runs,
            &registered,
            MASK_REFERENCE,
            &[
                ("operator_mask", OPERATOR_TEXT),
                ("known_band", KNOWN_TEXT),
                ("calibration", CALIBRATION_TEXT),
                ("grid", GRID_TEXT),
                ("tracking", TRACK_TEXT),
            ],
            MASK_SETTINGS,
            MASK_RUNS,
        );
        let digest = mask_digest(&self.mask)?;
        let source = json!({
            "session_id": conditions.session_id,
            "stream_id": conditions.stream_id,
            "from": conditions.from,
            "until": conditions.until,
            "boundary": boundary,
            "sweeps": conditions.sweeps,
            "record_sha256": record,
            "mask_sha256": digest,
        });
        let period = json!({
            "method": MASK_METHOD,
            "source": source,
            "conditions": conditions,
            "runs": runs,
            "registered": registered,
            "regions": regions,
            "peak": peak,
            "not_established": limits,
        });
        Ok(MaskEnvelope {
            source,
            mask: self.mask,
            period,
        })
    }
}

pub fn render_relative(relative: &Value) -> Result<String, String> {
    let conditions: PeriodConditions = serde_json::from_value(relative["conditions"].clone())
        .map_err(|_| "Некорректный артефакт относительного порога".to_owned())?;
    let parameters = &relative["parameters"];
    let tail = format!(
        "Порог каждого свипа — скользящая медиана в окне {} с запасом {} dB, у краёв сетки окно короче; регистрируется уровень строго выше него.",
        plural(
            parameters["window_points"].as_u64().unwrap_or(0) as usize,
            "частотный отсчёт",
            "частотных отсчёта",
            "частотных отсчётов"
        ),
        decimal_text(parameters["margin_db"].as_f64().unwrap_or(0.0)),
    );
    Ok(render_period(
        relative,
        RELATIVE_VOICE,
        "Относительный порог за период по архиву сеанса",
        "Описывает, где за период уровень стоял выше порога своего свипа — локальной медианы соседних отсчётов с запасом. Это не заключение об отсутствии устройств.",
        &conditions_text(&conditions, &tail),
    ))
}

pub fn render_mask(period: &Value, mask: &Value) -> Result<String, String> {
    let conditions: PeriodConditions = serde_json::from_value(period["conditions"].clone())
        .map_err(|_| "Некорректный артефакт маски за период".to_owned())?;
    let vertices = mask["vertices"].as_array().map(Vec::len).unwrap_or(0);
    let tail = format!(
        "Порог каждого свипа — линия маски «{}» из {}; между вершинами она идёт линейно в dBm; регистрируется уровень строго выше неё.",
        mask["name"].as_str().unwrap_or(""),
        plural(vertices, "вершины", "вершин", "вершин"),
    );
    Ok(render_period(
        period,
        MASK_VOICE,
        "Маска по таблице за период по архиву сеанса",
        "Описывает, где за период уровень стоял выше линии маски — пределов, заданных по частотам. Это не заключение об отсутствии устройств.",
        &conditions_text(&conditions, &tail),
    ))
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
