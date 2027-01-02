//! Pure Rust bit-exact port of `radioinspector.archive_baseline` (`archive_baseline_difference`)
//! and `radioinspector.baseline_export` (`openradioinspector-baseline-difference` v1).
//!
//! Builds a per-grid per-bin median baseline over a read-only archive period preceding the
//! observation period, compares every sweep of the observation period against the matching grid's
//! baseline (`level - baseline >= increase_db`), and renders character-exact Russian reports with
//! explicit disclaimers (`"не обнаружено" ≠ "отсутствует"`, baseline pollution & staleness, never
//! identifying a transmitter).

use crate::conclusion::LIMITS;
use crate::dossier::DossierDisclaimer;
use crate::journal::{
    decimal_text, frequency_text, hex_lower, parse_python_utc, period_bounds, plural, shown,
};
use crate::period::{MAX_STREAM_ID_CHARS, PeriodSweepInput, acquisition_settings_key};
use crate::stats::Middle;
use serde::{Deserialize, Serialize};
use serde_json::Value;
use sha2::{Digest, Sha256};
use std::collections::{HashMap, HashSet};

pub const METHOD: &str = "archive_baseline_difference";
pub const ARTIFACT_FORMAT: &str = "openradioinspector-baseline-difference";
pub const ARTIFACT_FORMAT_VERSION: u64 = 1;

pub const MAX_BASELINE_SWEEPS: usize = 10_000;
pub const MAX_BASELINE_VALUES: usize = 16_000_000;
pub const MAX_SHOWN_RUNS: usize = 10;
pub const MAX_SHOWN_BINS: usize = 10;
pub const MAX_INCREASE_DB: f64 = 120.0;
pub const COMPARISON: &str = "at_least";

pub const INCREASE_TEXT: &str = "Прирост должен быть конечным числом от 0 до 120 dB";
pub const NO_INCREASE: &str = "Для отличий от эталона нужен прирост dB";
pub const NO_OBSERVATION: &str =
    "Периоды не заданы: задайте конец эталона --baseline-until или начало наблюдения --from";
pub const BASELINE_FIRST: &str =
    "Период эталона должен кончиться не позже, чем начинается период наблюдения";
pub const BASELINE_ORDER: &str = "Конец эталона должен быть позже начала";
pub const NO_BASELINE: &str = "За период эталона нет свипов: эталон не строится";
pub const NO_SWEEPS: &str = "За период наблюдения нет свипов: отличия не строятся";

const SELECTION_TEXT: &str = "Заключение относится к свипам, записанным в архив к моменту чтения: свипы периода, поступившие позднее, в него не входили.";
const POLLUTED_TEXT: &str = "Эталон — медиана по свипам эталонного периода: передатчик, который работал больше чем в половине этих свипов, в эталон вошёл и отличием не станет.";
const STALE_TEXT: &str = "Эталон мог устареть: новое легальное оборудование, смена фона и условий измерения дают отличие, которое не является признаком закладки.";
const SOURCE_TEXT: &str = "Отличие от эталона — не опознание источника: сигнал выше эталона может быть и легальным, и сторонним; отождествление здесь не выполняется.";

fn with_spaces(number: usize) -> String {
    let digits = number.to_string();
    let mut parts = Vec::new();
    let mut end = digits.len();
    while end > 3 {
        parts.push(&digits[end - 3..end]);
        end -= 3;
    }
    parts.push(&digits[..end]);
    parts.reverse();
    parts.join(" ")
}

fn is_one(count: usize) -> bool {
    count % 10 == 1 && count % 100 != 11
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct BaselineRequest {
    pub stream_id: Option<String>,
    pub baseline_from: Option<String>,
    pub baseline_from_us: Option<i64>,
    pub baseline_until: String,
    pub baseline_until_us: i64,
    pub from: String,
    pub from_us: i64,
    pub until: Option<String>,
    pub until_us: Option<i64>,
    pub increase_db: f64,
}

pub fn validate_increase_value(value: &Value) -> Result<f64, String> {
    if value.is_null() {
        return Err(NO_INCREASE.to_owned());
    }
    if value.is_boolean() {
        return Err(INCREASE_TEXT.to_owned());
    }
    let Some(v) = value.as_f64() else {
        return Err(INCREASE_TEXT.to_owned());
    };
    if !v.is_finite() || !(0.0..=MAX_INCREASE_DB).contains(&v) {
        return Err(INCREASE_TEXT.to_owned());
    }
    Ok(if v == 0.0 { 0.0 } else { v })
}

pub fn validate_baseline_request(payload: &Value) -> Result<BaselineRequest, String> {
    let Some(obj) = payload.as_object() else {
        return Err("Некорректный запрос отличий от эталона".to_owned());
    };
    for key in obj.keys() {
        if !matches!(
            key.as_str(),
            "stream_id" | "baseline_from" | "baseline_until" | "from" | "until" | "increase_db"
        ) {
            return Err(
                "Запрос отличий от эталона принимает increase_db и необязательные stream_id, baseline_from, baseline_until, from, until"
                    .to_owned(),
            );
        }
    }
    let Some(inc_val) = obj.get("increase_db") else {
        return Err(
            "Запрос отличий от эталона принимает increase_db и необязательные stream_id, baseline_from, baseline_until, from, until"
                .to_owned(),
        );
    };
    let increase_db = validate_increase_value(inc_val)?;

    let stream_id = match obj.get("stream_id") {
        None | Some(Value::Null) => None,
        Some(Value::String(s))
            if !s.trim().is_empty() && s.chars().count() <= MAX_STREAM_ID_CHARS =>
        {
            Some(s.clone())
        }
        _ => {
            return Err(
                "stream_id должен быть непустой строкой до 128 символов или null".to_owned(),
            );
        }
    };

    let raw_base_from = match obj.get("baseline_from") {
        None | Some(Value::Null) => None,
        Some(Value::String(s)) => Some(s.as_str()),
        _ => return Err("время начала эталона должно быть ISO-строкой".to_owned()),
    };
    let raw_base_until = match obj.get("baseline_until") {
        None | Some(Value::Null) => None,
        Some(Value::String(s)) => Some(s.as_str()),
        _ => return Err("время конца эталона должно быть ISO-строкой".to_owned()),
    };
    let raw_from = match obj.get("from") {
        None | Some(Value::Null) => None,
        Some(Value::String(s)) => Some(s.as_str()),
        _ => return Err("время начала периода должно быть ISO-строкой".to_owned()),
    };
    let raw_until = match obj.get("until") {
        None | Some(Value::Null) => None,
        Some(Value::String(s)) => Some(s.as_str()),
        _ => return Err("время конца периода должно быть ISO-строкой".to_owned()),
    };

    let begin = raw_base_from
        .map(|s| parse_python_utc(s, "время начала эталона"))
        .transpose()?;
    let end = raw_base_until
        .map(|s| parse_python_utc(s, "время конца эталона"))
        .transpose()?;
    let obs_start_raw = match raw_from {
        Some(s) => s,
        None => match raw_base_until {
            Some(u) => u,
            None => return Err(NO_OBSERVATION.to_owned()),
        },
    };
    let (obs_begin, obs_end) = period_bounds(Some(obs_start_raw), raw_until)?;
    let (obs_from_us, obs_from_str) = obs_begin.expect("obs_start_raw is Some");
    let (eff_end_us, eff_end_str) = end.unwrap_or_else(|| (obs_from_us, obs_from_str.clone()));
    if let Some((b_us, _)) = &begin
        && eff_end_us <= *b_us
    {
        return Err(BASELINE_ORDER.to_owned());
    }
    if eff_end_us > obs_from_us {
        return Err(BASELINE_FIRST.to_owned());
    }

    Ok(BaselineRequest {
        stream_id,
        baseline_from: begin.as_ref().map(|(_, s)| s.clone()),
        baseline_from_us: begin.map(|(us, _)| us),
        baseline_until: eff_end_str,
        baseline_until_us: eff_end_us,
        from: obs_from_str,
        from_us: obs_from_us,
        until: obs_end.as_ref().map(|(_, s)| s.clone()),
        until_us: obs_end.map(|(us, _)| us),
        increase_db,
    })
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct BaselineSource {
    pub session_id: String,
    pub stream_id: String,
    pub from: Option<String>,
    pub until: Option<String>,
    pub baseline_from: Option<String>,
    pub baseline_until: String,
    pub boundary: u64,
    pub sweeps: usize,
    pub baseline_sweeps: usize,
    pub record_sha256: String,
    pub baseline_sha256: String,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct BaselinePeriodInfo {
    pub from: Option<String>,
    pub until: Option<String>,
    pub started_at: String,
    pub ended_at: String,
    pub duration_seconds: f64,
    pub before_seconds: Option<f64>,
    pub after_seconds: Option<f64>,
    pub sweeps: usize,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct BaselineConditions {
    pub session_id: String,
    pub stream_id: String,
    pub from: Option<String>,
    pub until: Option<String>,
    pub started_at: String,
    pub ended_at: String,
    pub duration_seconds: f64,
    pub before_seconds: Option<f64>,
    pub after_seconds: Option<f64>,
    pub sweeps: usize,
    pub boundary: u64,
    pub increase_db: f64,
    pub comparison: String,
    pub baseline: BaselinePeriodInfo,
    pub between_seconds: f64,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct BaselineRunRegistered {
    pub increase_db: f64,
    pub comparison: String,
    pub exceeding_samples: usize,
    pub samples: usize,
    pub bins_with_exceedance: usize,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct BaselineBinEntry {
    pub offset: usize,
    pub frequency_hz: i64,
    pub baseline_dbm: f64,
    pub exceeding: usize,
    pub samples: usize,
    pub increase_db: f64,
    pub level_dbm: f64,
    pub sweep_id: String,
    pub first_at: String,
    pub last_at: String,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct BaselinePeakEntry {
    pub offset: usize,
    pub frequency_hz: i64,
    pub baseline_dbm: f64,
    pub exceeding: usize,
    pub samples: usize,
    pub increase_db: f64,
    pub level_dbm: f64,
    pub sweep_id: String,
    pub first_at: String,
    pub last_at: String,
    pub run: usize,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct BaselineRun {
    pub started_at: String,
    pub ended_at: String,
    pub duration_seconds: f64,
    pub first_sweep_id: String,
    pub last_sweep_id: String,
    pub min_hz: i64,
    pub max_hz: i64,
    pub points: usize,
    pub sweeps: usize,
    pub compared: bool,
    pub baseline_sweeps: Option<usize>,
    pub settings_variants: Option<usize>,
    pub registered: Option<BaselineRunRegistered>,
    pub baseline_levels: Option<Vec<f64>>,
    pub bins: Option<Vec<BaselineBinEntry>>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct BaselineRegisteredTotal {
    pub increase_db: f64,
    pub comparison: String,
    pub exceeding_samples: usize,
    pub samples: usize,
    pub runs_compared: usize,
    pub runs_without_baseline: usize,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct BaselineDifferenceSummary {
    pub method: String,
    pub source: BaselineSource,
    pub conditions: BaselineConditions,
    pub runs: Vec<BaselineRun>,
    pub registered: BaselineRegisteredTotal,
    pub peak: Option<BaselinePeakEntry>,
    pub not_established: Vec<DossierDisclaimer>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct ArchiveBaselineEnvelope {
    pub source: BaselineSource,
    pub increase_db: f64,
    pub difference: BaselineDifferenceSummary,
}

struct GridReference {
    grid: Vec<i64>,
    /// Recorded levels, one row per sweep.
    rows: Vec<f64>,
    sweeps: usize,
    settings: HashSet<String>,
    levels: Vec<f64>,
}

impl GridReference {
    fn new(grid: Vec<i64>) -> Self {
        Self {
            grid,
            rows: Vec::new(),
            sweeps: 0,
            settings: HashSet::new(),
            levels: Vec::new(),
        }
    }

    fn add(&mut self, levels: &[f64]) -> Result<(), String> {
        if self.sweeps >= MAX_BASELINE_SWEEPS {
            return Err(format!(
                "За период эталона записано {} свипов с одной сеткой, это больше {}; сузьте период эталона ключами --baseline-from и --baseline-until",
                self.sweeps + 1,
                with_spaces(MAX_BASELINE_SWEEPS),
            ));
        }
        let next_values = (self.sweeps + 1) * self.grid.len();
        if next_values > MAX_BASELINE_VALUES {
            return Err(format!(
                "Эталон одной сетки — {} значений, это больше {}; сузьте период эталона ключами --baseline-from и --baseline-until",
                with_spaces(next_values),
                with_spaces(MAX_BASELINE_VALUES),
            ));
        }
        self.rows.extend_from_slice(levels);
        self.sweeps += 1;
        Ok(())
    }

    fn finish(&mut self) {
        let rows = std::mem::take(&mut self.rows);
        let (n, width) = (self.sweeps, self.grid.len());
        let mut medians = Vec::with_capacity(width);
        // Transpose a block of columns at a time to stay cache friendly.
        const BLOCK: usize = 16;
        let mut block = vec![0.0; BLOCK * n];
        for start in (0..width).step_by(BLOCK) {
            let span = BLOCK.min(width - start);
            for (row, values) in rows.chunks_exact(width).enumerate() {
                for (offset, &value) in values[start..start + span].iter().enumerate() {
                    block[offset * n + row] = value;
                }
            }
            medians.extend(block[..span * n].chunks_exact_mut(n).map(column_median));
        }
        self.levels = medians;
    }
}

fn column_median(column: &mut [f64]) -> f64 {
    // `np.sort(axis=0)` orders `-0.0` before `+0.0` (`f64::total_cmp`).
    let Middle { low, high, even } = Middle::select(column);
    if !even {
        high
    } else if low.abs().max(high.abs()) > 8.988_465_674_311_579e307 {
        low / 2.0 + high / 2.0
    } else {
        (low + high) / 2.0
    }
}

struct ActiveObservationRun {
    grid: Vec<i64>,
    started_at: String,
    started_us: i64,
    first_id: String,
    sweeps: usize,
    ended_at: String,
    ended_us: i64,
    last_id: String,
    compared: bool,
    baseline_sweeps: Option<usize>,
    baseline_settings: HashSet<String>,
    baseline_levels: Vec<f64>,
    settings: HashSet<String>,
    counts: Vec<usize>,
    rises: Vec<Option<f64>>,
    levels: Vec<Option<f64>>,
    sweep_ids: Vec<String>,
    first_at: Vec<Option<String>>,
    last_at: Vec<Option<String>>,
}

impl ActiveObservationRun {
    fn new(item: &PeriodSweepInput<'_>, reference: Option<&GridReference>) -> Self {
        let points = item.frequencies_hz.len();
        let (compared, baseline_sweeps, baseline_settings, baseline_levels) = match reference {
            Some(r) => (true, Some(r.sweeps), r.settings.clone(), r.levels.clone()),
            None => (false, None, HashSet::new(), Vec::new()),
        };
        Self {
            grid: item.frequencies_hz.to_vec(),
            started_at: item.started_at.to_owned(),
            started_us: item.started_us,
            first_id: item.id.to_owned(),
            sweeps: 0,
            ended_at: String::new(),
            ended_us: 0,
            last_id: String::new(),
            compared,
            baseline_sweeps,
            baseline_settings,
            baseline_levels,
            settings: HashSet::new(),
            counts: vec![0; points],
            rises: vec![None; points],
            levels: vec![None; points],
            sweep_ids: vec![String::new(); points],
            first_at: vec![None; points],
            last_at: vec![None; points],
        }
    }

    fn add(
        &mut self,
        item: &PeriodSweepInput<'_>,
        settings_key: String,
        increase: f64,
    ) -> Result<(), String> {
        if self.compared {
            for (offset, (&lvl, &base_lvl)) in item
                .levels
                .iter()
                .zip(self.baseline_levels.iter())
                .enumerate()
            {
                let rise = lvl - base_lvl;
                if !rise.is_finite() {
                    return Err(format!(
                        "Разность уровней свипа {} с эталоном выходит за конечный числовой диапазон",
                        shown(item.id)
                    ));
                }
                if rise >= increase {
                    self.counts[offset] += 1;
                    if self.rises[offset].is_none_or(|best| rise > best) {
                        self.rises[offset] = Some(rise);
                        self.levels[offset] = Some(lvl);
                        self.sweep_ids[offset].clear();
                        self.sweep_ids[offset].push_str(item.id);
                    }
                    if self.first_at[offset].is_none() {
                        self.first_at[offset] = Some(item.started_at.to_owned());
                    }
                    self.last_at[offset] = Some(item.started_at.to_owned());
                }
            }
        }
        self.settings.insert(settings_key);
        self.sweeps += 1;
        if self.sweeps == 1 || item.ended_us >= self.ended_us {
            self.ended_us = item.ended_us;
            self.ended_at.clear();
            self.ended_at.push_str(item.ended_at);
        }
        self.last_id.clear();
        self.last_id.push_str(item.id);
        Ok(())
    }

    fn finish(self, increase: f64) -> BaselineRun {
        let points = self.grid.len();
        let min_hz = self.grid[0];
        let max_hz = self.grid[points - 1];
        let duration_seconds = ((self.ended_us - self.started_us) as f64) / 1_000_000.0;
        if !self.compared {
            return BaselineRun {
                started_at: self.started_at,
                ended_at: self.ended_at,
                duration_seconds,
                first_sweep_id: self.first_id,
                last_sweep_id: self.last_id,
                min_hz,
                max_hz,
                points,
                sweeps: self.sweeps,
                compared: false,
                baseline_sweeps: None,
                settings_variants: None,
                registered: None,
                baseline_levels: None,
                bins: None,
            };
        }
        let mut combined_settings = self.settings;
        for s in self.baseline_settings {
            combined_settings.insert(s);
        }
        let mut ranked: Vec<usize> = (0..points).filter(|&o| self.counts[o] > 0).collect();
        ranked.sort_by(|&a, &b| self.counts[b].cmp(&self.counts[a]).then_with(|| a.cmp(&b)));
        let exceeding_samples: usize = self.counts.iter().sum();
        let bins: Vec<BaselineBinEntry> = ranked
            .iter()
            .map(|&offset| BaselineBinEntry {
                offset,
                frequency_hz: self.grid[offset],
                baseline_dbm: self.baseline_levels[offset],
                exceeding: self.counts[offset],
                samples: self.sweeps,
                increase_db: self.rises[offset].expect("exceeding bin must record rise"),
                level_dbm: self.levels[offset].expect("exceeding bin must record level"),
                sweep_id: self.sweep_ids[offset].clone(),
                first_at: self.first_at[offset]
                    .clone()
                    .expect("exceeding bin must record first_at"),
                last_at: self.last_at[offset]
                    .clone()
                    .expect("exceeding bin must record last_at"),
            })
            .collect();
        BaselineRun {
            started_at: self.started_at,
            ended_at: self.ended_at,
            duration_seconds,
            first_sweep_id: self.first_id,
            last_sweep_id: self.last_id,
            min_hz,
            max_hz,
            points,
            sweeps: self.sweeps,
            compared: true,
            baseline_sweeps: self.baseline_sweeps,
            settings_variants: Some(combined_settings.len()),
            registered: Some(BaselineRunRegistered {
                increase_db: increase,
                comparison: COMPARISON.to_owned(),
                exceeding_samples,
                samples: self.sweeps * points,
                bins_with_exceedance: ranked.len(),
            }),
            baseline_levels: Some(self.baseline_levels),
            bins: Some(bins),
        }
    }
}

pub struct BaselineBuilder {
    increase: f64,
    // Baseline state
    base_owner: Option<(String, String)>,
    base_first_started: Option<(i64, String)>,
    base_max_ended: (i64, String),
    base_total: usize,
    base_hasher: Sha256,
    base_prev_order: Option<(i64, Vec<u8>)>,
    grids: HashMap<Vec<i64>, GridReference>,
    baseline_finalized: bool,
    // Observation state
    obs_owner: Option<(String, String)>,
    obs_first_started: Option<(i64, String)>,
    obs_max_ended: (i64, String),
    obs_total: usize,
    obs_hasher: Sha256,
    obs_prev_order: Option<(i64, Vec<u8>)>,
    runs: Vec<BaselineRun>,
    current_run: Option<ActiveObservationRun>,
    // Shared settings cache
    last_raw_settings: Option<Value>,
    last_settings_key: String,
}

impl BaselineBuilder {
    pub fn new(increase_db: f64) -> Self {
        Self {
            increase: increase_db,
            base_owner: None,
            base_first_started: None,
            base_max_ended: (0, String::new()),
            base_total: 0,
            base_hasher: Sha256::new(),
            base_prev_order: None,
            grids: HashMap::new(),
            baseline_finalized: false,
            obs_owner: None,
            obs_first_started: None,
            obs_max_ended: (0, String::new()),
            obs_total: 0,
            obs_hasher: Sha256::new(),
            obs_prev_order: None,
            runs: Vec::new(),
            current_run: None,
            last_raw_settings: None,
            last_settings_key: String::new(),
        }
    }

    fn settings_key_for(&mut self, item: &PeriodSweepInput<'_>) -> Result<String, String> {
        if self.last_raw_settings.as_ref() == Some(item.settings) {
            return Ok(self.last_settings_key.clone());
        }
        let key = acquisition_settings_key(item.settings, item.id)?;
        self.last_raw_settings = Some(item.settings.clone());
        self.last_settings_key.clone_from(&key);
        Ok(key)
    }

    pub fn add_baseline(&mut self, item: &PeriodSweepInput<'_>) -> Result<(), String> {
        if item.levels.len() != item.frequencies_hz.len() || item.frequencies_hz.is_empty() {
            return Err(format!(
                "Запись свипа {} в архиве повреждена",
                shown(item.id)
            ));
        }
        let order = (item.started_us, item.id.as_bytes().to_vec());
        if let Some(prev) = &self.base_prev_order
            && order <= *prev
        {
            return Err("Свипы периода должны идти в порядке времени начала".to_owned());
        }
        match &self.base_owner {
            None => {
                self.base_owner = Some((item.session_id.to_owned(), item.stream_id.to_owned()));
                self.base_first_started = Some((item.started_us, item.started_at.to_owned()));
                self.base_max_ended = (item.ended_us, item.ended_at.to_owned());
            }
            Some((sess, strm)) => {
                if sess != item.session_id || strm != item.stream_id {
                    return Err("Свипы периода принадлежат разным сеансам или потокам".to_owned());
                }
                if item.ended_us >= self.base_max_ended.0 {
                    self.base_max_ended = (item.ended_us, item.ended_at.to_owned());
                }
            }
        }
        let settings_key = self.settings_key_for(item)?;
        let reference = self
            .grids
            .entry(item.frequencies_hz.to_vec())
            .or_insert_with(|| GridReference::new(item.frequencies_hz.to_vec()));
        reference.add(item.levels)?;
        reference.settings.insert(settings_key);
        self.base_prev_order = Some(order);
        self.base_hasher.update(item.sha256);
        self.base_total += 1;
        Ok(())
    }

    pub fn finish_baseline(&mut self) -> Result<(), String> {
        if self.base_first_started.is_none() {
            return Err(NO_BASELINE.to_owned());
        }
        if !self.baseline_finalized {
            for reference in self.grids.values_mut() {
                reference.finish();
            }
            self.baseline_finalized = true;
        }
        Ok(())
    }

    pub fn add_observed(&mut self, item: &PeriodSweepInput<'_>) -> Result<(), String> {
        if !self.baseline_finalized {
            self.finish_baseline()?;
        }
        if item.levels.len() != item.frequencies_hz.len() || item.frequencies_hz.is_empty() {
            return Err(format!(
                "Запись свипа {} в архиве повреждена",
                shown(item.id)
            ));
        }
        let order = (item.started_us, item.id.as_bytes().to_vec());
        if let Some(prev) = &self.obs_prev_order
            && order <= *prev
        {
            return Err("Свипы периода должны идти в порядке времени начала".to_owned());
        }
        match &self.obs_owner {
            None => {
                let (base_sess, base_strm) = self
                    .base_owner
                    .as_ref()
                    .ok_or_else(|| NO_BASELINE.to_owned())?;
                if base_sess != item.session_id || base_strm != item.stream_id {
                    return Err(
                        "Свипы эталона и наблюдения принадлежат разным сеансам или потокам"
                            .to_owned(),
                    );
                }
                self.obs_owner = Some((item.session_id.to_owned(), item.stream_id.to_owned()));
                self.obs_first_started = Some((item.started_us, item.started_at.to_owned()));
                self.obs_max_ended = (item.ended_us, item.ended_at.to_owned());
            }
            Some((sess, strm)) => {
                if sess != item.session_id || strm != item.stream_id {
                    return Err("Свипы периода принадлежат разным сеансам или потокам".to_owned());
                }
                if item.ended_us >= self.obs_max_ended.0 {
                    self.obs_max_ended = (item.ended_us, item.ended_at.to_owned());
                }
            }
        }
        let settings_key = self.settings_key_for(item)?;
        let need_new_run = self
            .current_run
            .as_ref()
            .is_none_or(|r| r.grid.as_slice() != item.frequencies_hz);
        if need_new_run {
            if let Some(prev_run) = self.current_run.take() {
                self.runs.push(prev_run.finish(self.increase));
            }
            let reference = self.grids.get(item.frequencies_hz);
            self.current_run = Some(ActiveObservationRun::new(item, reference));
        }
        self.current_run
            .as_mut()
            .expect("current_run initialized")
            .add(item, settings_key, self.increase)?;
        self.obs_prev_order = Some(order);
        self.obs_hasher.update(item.sha256);
        self.obs_total += 1;
        Ok(())
    }

    pub fn finish(
        mut self,
        request: &BaselineRequest,
        boundary: u64,
    ) -> Result<ArchiveBaselineEnvelope, String> {
        if !self.baseline_finalized {
            self.finish_baseline()?;
        }
        if let Some(last_run) = self.current_run.take() {
            self.runs.push(last_run.finish(self.increase));
        }
        let Some((session_id, stream_id)) = self.obs_owner else {
            return Err(NO_SWEEPS.to_owned());
        };
        let (obs_started_us, obs_started_at) = self
            .obs_first_started
            .expect("non-empty observation sweeps must have start time");
        let (obs_ended_us, obs_ended_at) = self.obs_max_ended;
        let (base_started_us, base_started_at) = self
            .base_first_started
            .expect("non-empty baseline sweeps must have start time");
        let (base_ended_us, base_ended_at) = self.base_max_ended;

        let obs_duration_seconds = ((obs_ended_us - obs_started_us) as f64) / 1_000_000.0;
        let obs_before_seconds =
            Some((obs_started_us - request.from_us).max(0) as f64 / 1_000_000.0);
        let obs_after_seconds = request
            .until_us
            .map(|u| (u - obs_ended_us).max(0) as f64 / 1_000_000.0);

        let base_duration_seconds = ((base_ended_us - base_started_us) as f64) / 1_000_000.0;
        let base_before_seconds = request
            .baseline_from_us
            .map(|b| (base_started_us - b).max(0) as f64 / 1_000_000.0);
        let base_after_seconds =
            Some((request.baseline_until_us - base_ended_us).max(0) as f64 / 1_000_000.0);

        let between_seconds = ((obs_started_us - base_ended_us) as f64) / 1_000_000.0;

        let baseline_info = BaselinePeriodInfo {
            from: request.baseline_from.clone(),
            until: Some(request.baseline_until.clone()),
            started_at: base_started_at,
            ended_at: base_ended_at,
            duration_seconds: base_duration_seconds,
            before_seconds: base_before_seconds,
            after_seconds: base_after_seconds,
            sweeps: self.base_total,
        };

        let conditions = BaselineConditions {
            session_id: session_id.clone(),
            stream_id: stream_id.clone(),
            from: Some(request.from.clone()),
            until: request.until.clone(),
            started_at: obs_started_at,
            ended_at: obs_ended_at,
            duration_seconds: obs_duration_seconds,
            before_seconds: obs_before_seconds,
            after_seconds: obs_after_seconds,
            sweeps: self.obs_total,
            boundary,
            increase_db: self.increase,
            comparison: COMPARISON.to_owned(),
            baseline: baseline_info,
            between_seconds,
        };

        let mut exceeding_samples = 0_usize;
        let mut samples = 0_usize;
        let mut runs_compared = 0_usize;
        let mut peak: Option<BaselinePeakEntry> = None;

        for (idx, run) in self.runs.iter().enumerate() {
            let run_number = idx + 1;
            if run.compared
                && let Some(reg) = &run.registered
            {
                runs_compared += 1;
                exceeding_samples += reg.exceeding_samples;
                samples += reg.samples;
            }
            if let Some(bins) = &run.bins {
                for entry in bins {
                    if peak
                        .as_ref()
                        .is_none_or(|best| entry.increase_db > best.increase_db)
                    {
                        peak = Some(BaselinePeakEntry {
                            offset: entry.offset,
                            frequency_hz: entry.frequency_hz,
                            baseline_dbm: entry.baseline_dbm,
                            exceeding: entry.exceeding,
                            samples: entry.samples,
                            increase_db: entry.increase_db,
                            level_dbm: entry.level_dbm,
                            sweep_id: entry.sweep_id.clone(),
                            first_at: entry.first_at.clone(),
                            last_at: entry.last_at.clone(),
                            run: run_number,
                        });
                    }
                }
            }
        }

        let registered = BaselineRegisteredTotal {
            increase_db: self.increase,
            comparison: COMPARISON.to_owned(),
            exceeding_samples,
            samples,
            runs_compared,
            runs_without_baseline: self.runs.len() - runs_compared,
        };

        let not_established = build_baseline_limits(&conditions, &self.runs, &registered);

        let record_sha256 = hex_lower(&self.obs_hasher.finalize());
        let baseline_sha256 = hex_lower(&self.base_hasher.finalize());

        let source = BaselineSource {
            session_id,
            stream_id,
            from: conditions.from.clone(),
            until: conditions.until.clone(),
            baseline_from: conditions.baseline.from.clone(),
            baseline_until: request.baseline_until.clone(),
            boundary,
            sweeps: self.obs_total,
            baseline_sweeps: self.base_total,
            record_sha256,
            baseline_sha256,
        };

        let difference = BaselineDifferenceSummary {
            method: METHOD.to_owned(),
            source: source.clone(),
            conditions,
            runs: self.runs,
            registered,
            peak,
            not_established,
        };

        Ok(ArchiveBaselineEnvelope {
            source,
            increase_db: self.increase,
            difference,
        })
    }
}

fn edges_phrase(before: Option<f64>, after: Option<f64>) -> String {
    let mut ends = Vec::new();
    if let Some(b) = before
        && b > 0.0
    {
        ends.push(format!("до первого свипа {} с", decimal_text(b)));
    }
    if let Some(a) = after
        && a > 0.0
    {
        ends.push(format!("после последнего {} с", decimal_text(a)));
    }
    ends.join(" и ")
}

fn build_baseline_limits(
    conditions: &BaselineConditions,
    runs: &[BaselineRun],
    registered: &BaselineRegisteredTotal,
) -> Vec<DossierDisclaimer> {
    let mut limits = vec![
        DossierDisclaimer {
            code: "selection".to_owned(),
            text: SELECTION_TEXT.to_owned(),
        },
        DossierDisclaimer {
            code: LIMITS[0].0.to_owned(),
            text: LIMITS[0].1.to_owned(),
        },
        DossierDisclaimer {
            code: "probability".to_owned(),
            text: "Вероятность обнаружения не оценивалась: расчёт сравнивает записанные уровни с эталоном той же записи и не моделирует приёмник, отношение сигнал/шум и детектор."
                .to_owned(),
        },
        DossierDisclaimer {
            code: LIMITS[2].0.to_owned(),
            text: LIMITS[2].1.to_owned(),
        },
        DossierDisclaimer {
            code: "polluted".to_owned(),
            text: POLLUTED_TEXT.to_owned(),
        },
        DossierDisclaimer {
            code: "stale".to_owned(),
            text: STALE_TEXT.to_owned(),
        },
    ];
    if registered.exceeding_samples > 0 {
        limits.push(DossierDisclaimer {
            code: "identification".to_owned(),
            text: SOURCE_TEXT.to_owned(),
        });
    }
    if registered.runs_without_baseline > 0 {
        let uncompared_points: usize = runs
            .iter()
            .filter(|r| !r.compared)
            .map(|r| r.sweeps * r.points)
            .sum();
        limits.push(DossierDisclaimer {
            code: "other_grid".to_owned(),
            text: format!(
                "В {} наблюдения другая сетка, которой в эталоне нет: {} не сравнивались и в расчёт не входят.",
                plural(registered.runs_without_baseline, "участке", "участках", "участках"),
                plural(uncompared_points, "отсчёт", "отсчёта", "отсчётов"),
            ),
        });
    }
    let varied: Vec<usize> = runs
        .iter()
        .enumerate()
        .filter_map(|(i, r)| {
            if r.compared && r.settings_variants.unwrap_or(0) > 1 {
                Some(i + 1)
            } else {
                None
            }
        })
        .collect();
    if !varied.is_empty() {
        let where_text = if varied.len() <= 3 {
            varied
                .iter()
                .map(|n| format!("участка {n}"))
                .collect::<Vec<_>>()
                .join(" и ")
        } else {
            plural(varied.len(), "участка", "участков", "участков")
        };
        limits.push(DossierDisclaimer {
            code: "different_settings".to_owned(),
            text: format!(
                "Настройки свипа различаются внутри эталона и наблюдения {where_text}: уровни сравнивались при разных условиях измерения."
            ),
        });
    }
    if conditions.before_seconds.is_some_and(|b| b > 0.0)
        || conditions.after_seconds.is_some_and(|a| a > 0.0)
    {
        limits.push(DossierDisclaimer {
            code: "period_edges".to_owned(),
            text: format!(
                "Период задан шире записи: {} свипов потока в архиве нет, наблюдение в это время не оценивалось.",
                edges_phrase(conditions.before_seconds, conditions.after_seconds),
            ),
        });
    }
    if conditions.baseline.before_seconds.is_some_and(|b| b > 0.0)
        || conditions.baseline.after_seconds.is_some_and(|a| a > 0.0)
    {
        limits.push(DossierDisclaimer {
            code: "baseline_edges".to_owned(),
            text: format!(
                "Период эталона задан шире записи: {} свипов потока в архиве нет, эталон по ним не строился.",
                edges_phrase(conditions.baseline.before_seconds, conditions.baseline.after_seconds),
            ),
        });
    }
    limits
}

fn period_of_text(from: Option<&str>, until: Option<&str>) -> String {
    match (from, until) {
        (Some(s), Some(u)) => format!("с {s} по {u}"),
        (Some(s), None) => format!("с {s}, конец не ограничен"),
        (None, Some(u)) => format!("до {u}, начало не ограничено"),
        (None, None) => "не ограничен".to_owned(),
    }
}

fn record_phrase(started_at: &str, ended_at: &str, duration_seconds: f64, sweeps: usize) -> String {
    format!(
        "свипы записаны с {started_at} по {ended_at}, {} с: {}",
        decimal_text(duration_seconds),
        plural(sweeps, "свип", "свипа", "свипов"),
    )
}

fn conditions_text(conditions: &BaselineConditions) -> String {
    let between = conditions.between_seconds;
    let gap_phrase = if between >= 0.0 {
        format!("через {} с после конца эталона", decimal_text(between))
    } else {
        format!(
            "за {} с до конца последнего свипа эталона",
            decimal_text(-between)
        )
    };
    let base = &conditions.baseline;
    format!(
        "Условия. Сеанс {}, поток {}. Эталон: период {}; {}. Наблюдение: период {}; {}, {gap_phrase}; учтены свипы, поступившие в архив с порядковым номером не больше {}. Отличие — уровень частоты не менее чем на {} dB выше эталона.",
        shown(&conditions.session_id),
        shown(&conditions.stream_id),
        period_of_text(base.from.as_deref(), base.until.as_deref()),
        record_phrase(
            &base.started_at,
            &base.ended_at,
            base.duration_seconds,
            base.sweeps
        ),
        period_of_text(conditions.from.as_deref(), conditions.until.as_deref()),
        record_phrase(
            &conditions.started_at,
            &conditions.ended_at,
            conditions.duration_seconds,
            conditions.sweeps,
        ),
        conditions.boundary,
        decimal_text(conditions.increase_db),
    )
}

fn bin_text(entry: &BaselineBinEntry) -> String {
    format!(
        "{} — {} из {} (эталон {} dBm, наибольший прирост {} dB, уровень {} dBm, свип {}, с {} по {})",
        frequency_text(entry.frequency_hz),
        entry.exceeding,
        entry.samples,
        decimal_text(entry.baseline_dbm),
        decimal_text(entry.increase_db),
        decimal_text(entry.level_dbm),
        shown(&entry.sweep_id),
        entry.first_at,
        entry.last_at,
    )
}

fn run_found_text(run: &BaselineRun) -> String {
    let reg = run
        .registered
        .as_ref()
        .expect("compared run has registered");
    let increase = decimal_text(reg.increase_db);
    let scale = format!(
        "{} × {}",
        plural(run.sweeps, "свип", "свипа", "свипов"),
        plural(
            run.points,
            "частотный отсчёт",
            "частотных отсчёта",
            "частотных отсчётов"
        ),
    );
    if reg.exceeding_samples == 0 {
        return format!(
            "По приросту {increase} dB отличий не зарегистрировано: все {} ({scale}) не выше эталона на этот прирост. Это не означает отсутствия устройств.",
            plural(reg.samples, "отсчёт", "отсчёта", "отсчётов"),
        );
    }
    let bins = run.bins.as_ref().expect("compared run has bins");
    let listed = bins
        .iter()
        .take(MAX_SHOWN_BINS)
        .map(bin_text)
        .collect::<Vec<_>>()
        .join("; ");
    let more = if reg.bins_with_exceedance > MAX_SHOWN_BINS {
        "; полный список — в артефакте отличий (--json)"
    } else {
        ""
    };
    let verb = if is_one(reg.exceeding_samples) {
        "зарегистрирован"
    } else {
        "зарегистрировано"
    };
    format!(
        "По приросту {increase} dB {verb} {} из {} ({scale}) — в {} из {}: {listed}{more}.",
        plural(reg.exceeding_samples, "отсчёт", "отсчёта", "отсчётов"),
        reg.samples,
        plural(
            reg.bins_with_exceedance,
            "частотном отсчёте",
            "частотных отсчётах",
            "частотных отсчётах"
        ),
        run.points,
    )
}

fn run_lines(number: usize, run: &BaselineRun) -> Vec<String> {
    let head = format!(
        "Участок {number}: с {} по {}, {} с; диапазон {}–{}, {}, {}",
        run.started_at,
        run.ended_at,
        decimal_text(run.duration_seconds),
        frequency_text(run.min_hz),
        frequency_text(run.max_hz),
        plural(
            run.points,
            "частотный отсчёт",
            "частотных отсчёта",
            "частотных отсчётов"
        ),
        plural(run.sweeps, "свип", "свипа", "свипов"),
    );
    if !run.compared {
        return vec![format!(
            "{head}; сетки в эталоне нет, участок не сравнивался."
        )];
    }
    let variants = run.settings_variants.unwrap_or(1);
    let settings = if variants == 1 {
        "одинаковы в эталоне и наблюдении".to_owned()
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
    vec![
        format!(
            "{head}; эталон — {} той же сетки; настройки свипа {settings}.",
            plural(run.baseline_sweeps.unwrap_or(0), "свип", "свипа", "свипов"),
        ),
        run_found_text(run),
    ]
}

fn total_text(difference: &BaselineDifferenceSummary) -> String {
    let reg = &difference.registered;
    let increase = decimal_text(reg.increase_db);
    if reg.runs_compared == 0 {
        return "Зарегистрированное за период. Ни один участок наблюдения не сравнивался с эталоном: их сетки в эталоне нет.".to_owned();
    }
    if reg.exceeding_samples == 0 {
        return format!(
            "Зарегистрированное за период. По приросту {increase} dB отличий не зарегистрировано: все {} не выше эталона на этот прирост. Это не означает отсутствия устройств.",
            plural(reg.samples, "отсчёт", "отсчёта", "отсчётов"),
        );
    }
    let places: usize = difference
        .runs
        .iter()
        .filter(|r| r.compared)
        .filter_map(|r| r.registered.as_ref().map(|x| x.bins_with_exceedance))
        .sum();
    let peak = difference
        .peak
        .as_ref()
        .expect("exceeding_samples > 0 has peak");
    let verb = if is_one(reg.exceeding_samples) {
        "зарегистрирован"
    } else {
        "зарегистрировано"
    };
    format!(
        "Зарегистрированное за период. По приросту {increase} dB {verb} {} из {} — в {} сетки. Наибольший прирост за период: {} dB на частоте {} — уровень {} dBm против эталона {} dBm, свип {}, участок {}.",
        plural(reg.exceeding_samples, "отсчёт", "отсчёта", "отсчётов"),
        reg.samples,
        plural(
            places,
            "частотном отсчёте",
            "частотных отсчётах",
            "частотных отсчётах"
        ),
        decimal_text(peak.increase_db),
        frequency_text(peak.frequency_hz),
        decimal_text(peak.level_dbm),
        decimal_text(peak.baseline_dbm),
        shown(&peak.sweep_id),
        peak.run,
    )
}

pub fn render_difference(difference: &BaselineDifferenceSummary) -> String {
    let mut lines = vec![
        "Отличия от эталона по архиву сеанса".to_owned(),
        String::new(),
        "Описывает, где наблюдение за период отличается от эталона — уровня каждой частоты сетки в эталонном периоде той же записи. Это не заключение об отсутствии устройств.".to_owned(),
        String::new(),
        conditions_text(&difference.conditions),
        String::new(),
    ];
    for (idx, run) in difference.runs.iter().take(MAX_SHOWN_RUNS).enumerate() {
        for line in run_lines(idx + 1, run) {
            lines.push(line);
        }
        lines.push(String::new());
    }
    if difference.runs.len() > MAX_SHOWN_RUNS {
        let hidden = difference.runs.len() - MAX_SHOWN_RUNS;
        lines.push(format!(
            "Ещё {} не показаны; их данные — в артефакте отличий (--json).",
            plural(hidden, "участок", "участка", "участков"),
        ));
        lines.push(String::new());
    }
    lines.push(total_text(difference));
    lines.push(String::new());
    lines.push("Что этим не доказано.".to_owned());
    for entry in &difference.not_established {
        lines.push(format!("- {}", entry.text));
    }
    lines.push(String::new());
    lines.join("\n")
}

pub fn export_difference_text(envelope: &ArchiveBaselineEnvelope) -> String {
    let src = &envelope.source;
    format!(
        "{}Источник: архив сеанса, эталон — {}, наблюдение — {}, SHA-256 записи эталона: {}, SHA-256 записи наблюдения: {}.\n",
        render_difference(&envelope.difference),
        plural(src.baseline_sweeps, "свип", "свипа", "свипов"),
        plural(src.sweeps, "свип", "свипа", "свипов"),
        src.baseline_sha256,
        src.record_sha256,
    )
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::journal::sweep_row_digest;
    use crate::stats::testing::{Rng, bits};
    use serde_json::json;

    const EXPECTED_EXAMPLE: &str = "Отличия от эталона по архиву сеанса\n\n\
Описывает, где наблюдение за период отличается от эталона — уровня каждой частоты сетки в эталонном периоде той же записи. Это не заключение об отсутствии устройств.\n\n\
Условия. Сеанс \"session\", поток \"stream\". Эталон: период до 2026-12-07T08:00:12Z, начало не ограничено; свипы записаны с 2026-12-07T08:00:00Z по 2026-12-07T08:00:11.500000Z, 11.5 с: 12 свипов. Наблюдение: период с 2026-12-07T08:00:12Z, конец не ограничен; свипы записаны с 2026-12-07T08:00:12Z по 2026-12-07T08:00:29.500000Z, 17.5 с: 18 свипов, через 0.5 с после конца эталона; учтены свипы, поступившие в архив с порядковым номером не больше 30. Отличие — уровень частоты не менее чем на 6 dB выше эталона.\n\n\
Участок 1: с 2026-12-07T08:00:12Z по 2026-12-07T08:00:29.500000Z, 17.5 с; диапазон 100 МГц–100.2 МГц, 3 частотных отсчёта, 18 свипов; эталон — 12 свипов той же сетки; настройки свипа одинаковы в эталоне и наблюдении.\n\
По приросту 6 dB зарегистрировано 6 отсчётов из 54 (18 свипов × 3 частотных отсчёта) — в 2 частотных отсчётах из 3: 100 МГц — 4 из 18 (эталон -90 dBm, наибольший прирост 46 dB, уровень -44 dBm, свип \"sweep-015\", с 2026-12-07T08:00:14Z по 2026-12-07T08:00:17Z); 100.1 МГц — 2 из 18 (эталон -91 dBm, наибольший прирост 31 dB, уровень -60 dBm, свип \"sweep-020\", с 2026-12-07T08:00:20Z по 2026-12-07T08:00:25Z).\n\n\
Зарегистрированное за период. По приросту 6 dB зарегистрировано 6 отсчётов из 54 — в 2 частотных отсчётах сетки. Наибольший прирост за период: 46 dB на частоте 100 МГц — уровень -44 dBm против эталона -90 dBm, свип \"sweep-015\", участок 1.\n\n\
Что этим не доказано.\n\
- Заключение относится к свипам, записанным в архив к моменту чтения: свипы периода, поступившие позднее, в него не входили.\n\
- «Не обнаружено» не означает «отсутствует»: молчащий или редко передающий передатчик, проводной, оптический или инфракрасный канал и экранированная техника могли не дать измеримого события.\n\
- Вероятность обнаружения не оценивалась: расчёт сравнивает записанные уровни с эталоном той же записи и не моделирует приёмник, отношение сигнал/шум и детектор.\n\
- Активный передатчик мог остаться незамеченным из-за антенны, поляризации, удалённости, недостаточного динамического диапазона или сильного соседнего сигнала.\n\
- Эталон — медиана по свипам эталонного периода: передатчик, который работал больше чем в половине этих свипов, в эталон вошёл и отличием не станет.\n\
- Эталон мог устареть: новое легальное оборудование, смена фона и условий измерения дают отличие, которое не является признаком закладки.\n\
- Отличие от эталона — не опознание источника: сигнал выше эталона может быть и легальным, и сторонним; отождествление здесь не выполняется.\n\
- Период эталона задан шире записи: после последнего 0.5 с свипов потока в архиве нет, эталон по ним не строился.\n\
Источник: архив сеанса, эталон — 12 свипов, наблюдение — 18 свипов, SHA-256 записи эталона: 84fa3bfe000e8cf90b9952b729baf304ea53b706256c572bdc2f82a5552cf966, SHA-256 записи наблюдения: bf897cd1a2a68965f45413c1a03e4ee02bea8da0b944620fc44ce64944db3cca.\n";

    #[test]
    fn validates_baseline_requests_and_period_ordering() {
        let ok = validate_baseline_request(&json!({
            "baseline_until": "2026-12-07T08:00:12+00:00",
            "increase_db": 6
        }))
        .unwrap();
        assert_eq!(ok.baseline_until, "2026-12-07T08:00:12Z");
        assert_eq!(ok.from, "2026-12-07T08:00:12Z");
        assert_eq!(ok.increase_db, 6.0);

        let from_only = validate_baseline_request(&json!({
            "from": "2026-12-07T08:00:12Z",
            "increase_db": -0.0
        }))
        .unwrap();
        assert_eq!(from_only.baseline_until, "2026-12-07T08:00:12Z");
        assert_eq!(from_only.increase_db.to_bits(), 0.0_f64.to_bits());

        for bad in [
            json!([]),
            json!({}),
            json!({"increase_db": 6}), // neither baseline_until nor from
            json!({"increase_db": true, "from": "2026-12-07T08:00:12Z"}),
            json!({"increase_db": -0.1, "from": "2026-12-07T08:00:12Z"}),
            json!({"increase_db": 120.1, "from": "2026-12-07T08:00:12Z"}),
            json!({
                "baseline_until": "2026-12-07T08:00:15Z",
                "from": "2026-12-07T08:00:12Z",
                "increase_db": 6
            }),
            json!({
                "baseline_from": "2026-12-07T08:00:12Z",
                "baseline_until": "2026-12-07T08:00:12Z",
                "increase_db": 6
            }),
        ] {
            assert!(validate_baseline_request(&bad).is_err(), "{bad}");
        }
    }

    #[test]
    fn renders_documented_thirty_sweep_example_and_both_sha256_bit_for_bit() {
        let grid = vec![100_000_000_i64, 100_100_000, 100_200_000];
        let freq_json = "[100000000,100100000,100200000]";
        let settings = json!({"adapter": "simulator", "rbw_hz": 10_000});
        let settings_json = r#"{"adapter":"simulator","rbw_hz":10000}"#;

        let req = validate_baseline_request(&json!({
            "baseline_until": "2026-12-07T08:00:12Z",
            "increase_db": 6
        }))
        .unwrap();
        let mut builder = BaselineBuilder::new(req.increase_db);

        for number in 0..30_usize {
            let levels: Vec<f64> = match number {
                14 => vec![-45.0, -91.0, -92.0],
                15 => vec![-44.0, -91.0, -92.0],
                16 => vec![-46.0, -91.0, -92.0],
                17 => vec![-45.0, -91.0, -92.0],
                20 => vec![-90.0, -60.0, -92.0],
                25 => vec![-90.0, -62.0, -92.0],
                _ => vec![-90.0, -91.0, -92.0],
            };
            let levels_json = serde_json::to_string(&levels).unwrap();
            let sweep_id = format!("sweep-{number:03}");
            let started_raw = format!("2026-12-07T08:00:{number:02}.000000Z");
            let ended_raw = format!("2026-12-07T08:00:{number:02}.500000Z");
            let (started_us, started_at) = parse_python_utc(&started_raw, "started_at").unwrap();
            let (ended_us, ended_at) = parse_python_utc(&ended_raw, "ended_at").unwrap();
            let sha256 = sweep_row_digest(&[
                &sweep_id,
                "session",
                "stream",
                &started_raw,
                &ended_raw,
                freq_json,
                &levels_json,
                "dBm",
                settings_json,
            ]);
            let input = PeriodSweepInput {
                id: &sweep_id,
                session_id: "session",
                stream_id: "stream",
                started_us,
                started_at: &started_at,
                ended_us,
                ended_at: &ended_at,
                frequencies_hz: &grid,
                levels: &levels,
                settings: &settings,
                sha256,
            };
            if number < 12 {
                builder.add_baseline(&input).unwrap();
            } else {
                builder.add_observed(&input).unwrap();
            }
        }

        let env = builder.finish(&req, 30).unwrap();
        assert_eq!(
            env.source.baseline_sha256,
            "84fa3bfe000e8cf90b9952b729baf304ea53b706256c572bdc2f82a5552cf966"
        );
        assert_eq!(
            env.source.record_sha256,
            "bf897cd1a2a68965f45413c1a03e4ee02bea8da0b944620fc44ce64944db3cca"
        );
        assert_eq!(export_difference_text(&env), EXPECTED_EXAMPLE);
    }

    fn reference_median(rows: &[Vec<f64>], bin: usize) -> f64 {
        let mut col: Vec<f64> = rows.iter().map(|row| row[bin]).collect();
        col.sort_by(f64::total_cmp);
        let mid = col.len() / 2;
        if col.len() % 2 == 1 {
            return col[mid];
        }
        let (low, high) = (col[mid - 1], col[mid]);
        if low.abs().max(high.abs()) > 8.988_465_674_311_579e307 {
            low / 2.0 + high / 2.0
        } else {
            (low + high) / 2.0
        }
    }

    fn baseline_of(rows: &[Vec<f64>]) -> Vec<f64> {
        let mut reference = GridReference::new((0..rows[0].len() as i64).collect());
        for row in rows {
            reference.add(row).unwrap();
        }
        reference.finish();
        assert_eq!(reference.rows.capacity(), 0);
        reference.levels
    }

    #[test]
    fn grid_reference_matches_sorted_columns() {
        let mut rng = Rng(11);
        for sweeps in [1, 2, 3, 4, 17, 64] {
            for width in [1, 15, 16, 17, 40] {
                for family in 0..4 {
                    let rows: Vec<_> = (0..sweeps).map(|_| rng.samples(width, family)).collect();
                    let expected: Vec<f64> =
                        (0..width).map(|bin| reference_median(&rows, bin)).collect();
                    assert_eq!(bits(&baseline_of(&rows)), bits(&expected));
                }
            }
        }
    }

    #[test]
    fn grid_reference_handles_signed_zero_and_overflow() {
        let odd = baseline_of(&[vec![0.0, 5.0], vec![-0.0, 1.0], vec![-0.0, 3.0]]);
        assert_eq!(bits(&odd), bits(&[-0.0, 3.0]));
        let even = baseline_of(&[vec![-0.0, f64::MAX], vec![-0.0, f64::MAX]]);
        assert_eq!(bits(&even), bits(&[-0.0, f64::MAX]));
    }

    #[test]
    fn grid_reference_refuses_sweeps_beyond_the_limit() {
        let mut reference = GridReference::new(vec![1]);
        for _ in 0..MAX_BASELINE_SWEEPS {
            reference.add(&[-90.0]).unwrap();
        }
        assert!(
            reference
                .add(&[-90.0])
                .unwrap_err()
                .contains("10001 свипов")
        );
    }
}
