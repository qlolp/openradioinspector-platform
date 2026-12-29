//! Pure Rust bit-exact port of `radioinspector.period_conclusion` (`archive_period_observation_conclusion`).
//!
//! Streams validated sweeps of a single session/stream period in record order (`started_at`, then
//! UTF-8 `id`), splitting constant-grid runs, counting strictly-greater threshold exceedances,
//! computing per-run timing-only intercept bounds (`detection_probability: None`), tracking
//! inter-sweep idle intervals, and rendering character-exact Russian reports.

use crate::canonical::python_canonical_json;
use crate::conclusion::{
    IDENTIFICATION_TEXT, LIMITS, RegisteredSummary, TimingBlock, WindowPeak, registered_summary,
    timing_block,
};
use crate::intercept::summarize_intercept_micros;
use crate::journal::{
    PercentRounding, decimal_text, frequency_text, hex_lower, is_one, percent_text,
    percent_text_rounded, period_bounds, plural, shown,
};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use sha2::{Digest, Sha256};
use std::collections::HashSet;

pub const METHOD: &str = "archive_period_observation_conclusion";
pub const MAX_LARGEST: usize = 5;
pub const MAX_SHOWN_RUNS: usize = 10;
pub const MAX_STREAM_ID_CHARS: usize = 128;

const SWEEP_METADATA_KEYS: [&str; 2] = ["sequence", "measurement_qualification"];

const SELECTION_TEXT: &str = "Заключение относится к свипам, записанным в архив к моменту чтения: свипы периода, поступившие позднее, в него не входили.";
const RUNS_TEXT: &str = "Границы по времени посчитаны отдельно для каждого участка и только по его свипам: в остальное время периода частота участка могла наблюдаться лишь другими участками, если их сетка её покрывает, и это в расчёт не входит.";
pub const DURATIONS_TEXT: &str =
    "Из длительностей не вышел список для расчёта: задайте длительности ключом --durations";

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct PeriodRequest {
    pub stream_id: Option<String>,
    pub from: Option<String>,
    pub from_us: Option<i64>,
    pub until: Option<String>,
    pub until_us: Option<i64>,
    pub threshold_dbm: f64,
    pub durations_seconds: Vec<f64>,
}

fn validate_durations(value: &Value) -> Result<Vec<f64>, String> {
    let Some(arr) = value.as_array() else {
        return Err(DURATIONS_TEXT.to_owned());
    };
    if arr.is_empty() || arr.len() > 16 {
        return Err(DURATIONS_TEXT.to_owned());
    }
    let mut out = Vec::with_capacity(arr.len());
    for item in arr {
        if item.is_boolean() {
            return Err(DURATIONS_TEXT.to_owned());
        }
        let Some(v) = item.as_f64() else {
            return Err(DURATIONS_TEXT.to_owned());
        };
        if !v.is_finite() || v <= 0.0 || v > 86_400.0 {
            return Err(DURATIONS_TEXT.to_owned());
        }
        // Every duration has already been validated as finite and strictly
        // positive, so the supplied bits are the final bits; a normalization
        // here could never change them.
        if out.contains(&v) {
            return Err(DURATIONS_TEXT.to_owned());
        }
        out.push(v);
    }
    out.sort_by(|a, b| a.total_cmp(b));
    Ok(out)
}

pub fn validate_period_request(payload: &Value) -> Result<PeriodRequest, String> {
    let Some(obj) = payload.as_object() else {
        return Err("Некорректный запрос заключения за период".to_owned());
    };
    let required = ["threshold_dbm", "durations_seconds"];
    if required.iter().any(|key| !obj.contains_key(*key))
        || obj.keys().any(|key| {
            !matches!(
                key.as_str(),
                "stream_id" | "from" | "until" | "threshold_dbm" | "durations_seconds"
            )
        })
    {
        return Err(
            "Запрос заключения за период принимает threshold_dbm, durations_seconds и необязательные stream_id, from, until"
                .to_owned(),
        );
    }
    let Some(thr_val) = obj.get("threshold_dbm") else {
        return Err("Для заключения за период нужен порог dBm".to_owned());
    };
    if thr_val.is_null() {
        return Err("Для заключения за период нужен порог dBm".to_owned());
    }
    if thr_val.is_boolean() {
        return Err("Порог должен быть конечным числом dBm".to_owned());
    }
    let Some(threshold_dbm) = thr_val.as_f64().filter(|v| v.is_finite()) else {
        return Err("Порог должен быть конечным числом dBm".to_owned());
    };

    let Some(dur_val) = obj.get("durations_seconds") else {
        return Err(DURATIONS_TEXT.to_owned());
    };
    let durations_seconds = validate_durations(dur_val)?;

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
    let (begin, end) = period_bounds(raw_from, raw_until)?;

    Ok(PeriodRequest {
        stream_id,
        from: begin.as_ref().map(|(_, s)| s.clone()),
        from_us: begin.map(|(us, _)| us),
        until: end.as_ref().map(|(_, s)| s.clone()),
        until_us: end.map(|(us, _)| us),
        threshold_dbm,
        durations_seconds,
    })
}

fn json_value_valid(value: &Value, nullable: bool) -> bool {
    match value {
        Value::Null => nullable,
        Value::Bool(_) | Value::String(_) => true,
        Value::Number(n) => n.as_f64().is_some_and(f64::is_finite),
        Value::Array(items) => items.iter().all(|item| json_value_valid(item, nullable)),
        Value::Object(map) => map.values().all(|item| json_value_valid(item, nullable)),
    }
}

/// Extract canonical JSON variant key for sweep `settings`, matching `sweep_settings.SettingsKeyCache`.
pub fn acquisition_settings_key(settings: &Value, sweep_id: &str) -> Result<String, String> {
    let err = || format!("Настройки свипа {} в архиве некорректны", shown(sweep_id));
    let Some(obj) = settings.as_object() else {
        return Err(err());
    };
    let mut recorded = serde_json::Map::new();
    for (key, value) in obj {
        if SWEEP_METADATA_KEYS.contains(&key.as_str()) {
            if !json_value_valid(value, true) {
                return Err(err());
            }
        } else {
            if !json_value_valid(value, false) {
                return Err(err());
            }
            recorded.insert(key.clone(), value.clone());
        }
    }
    if recorded.is_empty() {
        return Err(err());
    }
    python_canonical_json(&Value::Object(recorded)).map_err(|_| err())
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct PeriodSource {
    pub session_id: String,
    pub stream_id: String,
    pub from: Option<String>,
    pub until: Option<String>,
    pub boundary: u64,
    pub sweeps: usize,
    pub record_sha256: String,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct PeriodConditions {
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
    pub runs: usize,
    pub boundary: u64,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct PeriodRun {
    pub started_at: String,
    pub ended_at: String,
    pub duration_seconds: f64,
    pub first_sweep_id: String,
    pub last_sweep_id: String,
    pub min_hz: i64,
    pub max_hz: i64,
    pub points: usize,
    pub sweeps: usize,
    pub settings_variants: usize,
    pub registered: RegisteredSummary,
    pub peak: WindowPeak,
    pub timing: TimingBlock,
    pub period_share: f64,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct PeriodRegisteredTotal {
    pub threshold_dbm: f64,
    pub comparison: String,
    pub exceeding_samples: usize,
    pub samples: usize,
    pub runs_with_exceedance: usize,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct PeriodPeak {
    pub level: f64,
    pub frequency_hz: i64,
    pub offset: usize,
    pub sweep_id: String,
    pub run: usize,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct PeriodGapEntry {
    pub after_sweep_id: String,
    pub before_sweep_id: String,
    pub from: String,
    pub until: String,
    pub seconds: f64,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct PeriodBetweenSweeps {
    pub count: usize,
    pub total_seconds: f64,
    pub largest: Vec<PeriodGapEntry>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct PeriodDisclaimer {
    pub code: String,
    pub text: String,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct PeriodConclusion {
    pub method: String,
    pub source: PeriodSource,
    pub conditions: PeriodConditions,
    pub runs: Vec<PeriodRun>,
    pub registered: PeriodRegisteredTotal,
    pub peak: PeriodPeak,
    pub between_sweeps: PeriodBetweenSweeps,
    pub durations_seconds: Vec<f64>,
    pub detection_probability: Option<f64>,
    pub not_established: Vec<PeriodDisclaimer>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct PeriodConclusionEnvelope {
    pub source: PeriodSource,
    pub threshold_dbm: f64,
    pub durations_seconds: Vec<f64>,
    pub conclusion: PeriodConclusion,
}

#[derive(Debug, Clone)]
pub struct PeriodSweepInput<'a> {
    pub id: &'a str,
    pub session_id: &'a str,
    pub stream_id: &'a str,
    pub started_us: i64,
    pub started_at: &'a str,
    pub ended_us: i64,
    pub ended_at: &'a str,
    pub frequencies_hz: &'a [i64],
    pub levels: &'a [f64],
    pub settings: &'a Value,
    pub sha256: [u8; 32],
}

struct ActiveRun {
    grid: Vec<i64>,
    started_at: String,
    started_us: i64,
    first_id: String,
    counts: Vec<usize>,
    sweeps: usize,
    ended_at: String,
    ended_us: i64,
    last_id: String,
    starts_rel_us: Vec<i64>,
    ends_rel_us: Vec<i64>,
    settings_keys: HashSet<String>,
    peak: Option<(f64, usize, String)>,
}

impl ActiveRun {
    fn new(grid: Vec<i64>, started_at: &str, started_us: i64, first_id: &str) -> Self {
        let len = grid.len();
        Self {
            grid,
            started_at: started_at.to_owned(),
            started_us,
            first_id: first_id.to_owned(),
            counts: vec![0; len],
            sweeps: 0,
            ended_at: String::new(),
            ended_us: 0,
            last_id: String::new(),
            starts_rel_us: Vec::new(),
            ends_rel_us: Vec::new(),
            settings_keys: HashSet::new(),
            peak: None,
        }
    }

    fn add(&mut self, item: &PeriodSweepInput<'_>, settings_key: String, threshold: f64) {
        self.starts_rel_us.push(item.started_us - self.started_us);
        self.ends_rel_us.push(item.ended_us - self.started_us);
        self.sweeps += 1;
        self.settings_keys.insert(settings_key);

        let mut top = f64::NEG_INFINITY;
        let mut top_offset = 0usize;
        for (idx, &lvl) in item.levels.iter().enumerate() {
            if idx == 0 || lvl > top {
                top = lvl;
                top_offset = idx;
            }
        }
        if self.peak.as_ref().is_none_or(|(best, _, _)| top > *best) {
            self.peak = Some((top, top_offset, item.id.to_owned()));
        }
        if top > threshold {
            for (idx, &lvl) in item.levels.iter().enumerate() {
                if lvl > threshold {
                    self.counts[idx] += 1;
                }
            }
        }
        if self.sweeps == 1 || item.ended_us >= self.ended_us {
            self.ended_us = item.ended_us;
            self.ended_at = item.ended_at.to_owned();
        }
        self.last_id = item.id.to_owned();
    }

    fn finish(self, threshold: f64, durations: &[f64]) -> Result<PeriodRun, String> {
        let points = self.grid.len();
        let summary = summarize_intercept_micros(&self.starts_rel_us, &self.ends_rel_us, durations)
            .map_err(|e| e.to_owned())?;
        let (level, offset, sweep_id) = self
            .peak
            .ok_or_else(|| "За период нет свипов: заключение не строится".to_owned())?;
        let min_hz = self.grid[0];
        let max_hz = self.grid[points - 1];
        let registered = registered_summary(threshold, self.counts, &self.grid, self.sweeps);
        Ok(PeriodRun {
            started_at: self.started_at,
            ended_at: self.ended_at,
            duration_seconds: (self.ended_us - self.started_us) as f64 / 1_000_000.0,
            first_sweep_id: self.first_id,
            last_sweep_id: self.last_id,
            min_hz,
            max_hz,
            points,
            sweeps: self.sweeps,
            settings_variants: self.settings_keys.len(),
            registered,
            peak: WindowPeak {
                level,
                frequency_hz: self.grid[offset],
                offset,
                sweep_id,
            },
            timing: timing_block(&summary),
            period_share: 1.0,
        })
    }
}

pub struct PeriodBuilder {
    threshold: f64,
    durations: Vec<f64>,
    record_hasher: Sha256,
    gap_count: usize,
    gap_total_us: i64,
    gap_largest: Vec<(i64, i64, PeriodGapEntry)>,
    runs: Vec<PeriodRun>,
    current_run: Option<ActiveRun>,
    prev_order: Option<(i64, Vec<u8>)>,
    prev_ended_us: i64,
    prev_ended_str: String,
    prev_id: String,
    first_meta: Option<(String, String, i64, String)>,
    max_ended_us: i64,
    max_ended_at: String,
    total_sweeps: usize,
    last_raw_settings: Option<Value>,
    last_settings_key: String,
}

impl PeriodBuilder {
    pub fn new(threshold_dbm: f64, durations_seconds: Vec<f64>) -> Self {
        Self {
            threshold: threshold_dbm,
            durations: durations_seconds,
            record_hasher: Sha256::new(),
            gap_count: 0,
            gap_total_us: 0,
            gap_largest: Vec::new(),
            runs: Vec::new(),
            current_run: None,
            prev_order: None,
            prev_ended_us: 0,
            prev_ended_str: String::new(),
            prev_id: String::new(),
            first_meta: None,
            max_ended_us: 0,
            max_ended_at: String::new(),
            total_sweeps: 0,
            last_raw_settings: None,
            last_settings_key: String::new(),
        }
    }

    fn close_run(&mut self) -> Result<(), String> {
        if let Some(run) = self.current_run.take() {
            self.runs.push(run.finish(self.threshold, &self.durations)?);
        }
        Ok(())
    }

    pub fn add(&mut self, item: &PeriodSweepInput<'_>) -> Result<(), String> {
        if item.frequencies_hz.is_empty()
            || item.levels.len() != item.frequencies_hz.len()
            || item.ended_us < item.started_us
        {
            return Err(format!(
                "Свип {} в архиве некорректен: нужны время, частоты и конечные уровни dBm одной длины",
                shown(item.id)
            ));
        }
        let order = (item.started_us, item.id.as_bytes().to_vec());
        if let Some(prev) = &self.prev_order
            && order <= *prev
        {
            return Err("Свипы периода должны идти в порядке времени начала".to_owned());
        }
        if let Some((sess, strm, _, _)) = &self.first_meta {
            if item.session_id != sess || item.stream_id != strm {
                return Err("Свипы периода принадлежат разным сеансам или потокам".to_owned());
            }
            if item.ended_us >= self.max_ended_us {
                self.max_ended_us = item.ended_us;
                self.max_ended_at = item.ended_at.to_owned();
            }
        } else {
            self.first_meta = Some((
                item.session_id.to_owned(),
                item.stream_id.to_owned(),
                item.started_us,
                item.started_at.to_owned(),
            ));
            self.max_ended_us = item.ended_us;
            self.max_ended_at = item.ended_at.to_owned();
        }

        if self.prev_order.is_some() {
            let idle = item.started_us - self.prev_ended_us;
            let position = self.gap_count as i64;
            self.gap_count += 1;
            if idle > 0 {
                self.gap_total_us += idle;
                let key = (idle, -position);
                let qualifies = self.gap_largest.len() < MAX_LARGEST
                    || self
                        .gap_largest
                        .last()
                        .is_some_and(|last| key > (last.0, last.1));
                if qualifies {
                    self.gap_largest.push((
                        idle,
                        -position,
                        PeriodGapEntry {
                            after_sweep_id: self.prev_id.clone(),
                            before_sweep_id: item.id.to_owned(),
                            from: self.prev_ended_str.clone(),
                            until: item.started_at.to_owned(),
                            seconds: idle as f64 / 1_000_000.0,
                        },
                    ));
                    self.gap_largest
                        .sort_by_key(|a| std::cmp::Reverse((a.0, a.1)));
                    self.gap_largest.truncate(MAX_LARGEST);
                }
            }
        }

        self.prev_order = Some(order);
        self.prev_ended_us = item.ended_us;
        self.prev_ended_str = item.ended_at.to_owned();
        self.prev_id = item.id.to_owned();
        self.record_hasher.update(item.sha256);
        self.total_sweeps += 1;

        let settings_key = if self.last_raw_settings.as_ref() == Some(item.settings) {
            self.last_settings_key.clone()
        } else {
            let computed = acquisition_settings_key(item.settings, item.id)?;
            self.last_raw_settings = Some(item.settings.clone());
            self.last_settings_key.clone_from(&computed);
            computed
        };

        let grid_changed = self
            .current_run
            .as_ref()
            .is_none_or(|r| r.grid.as_slice() != item.frequencies_hz);
        if grid_changed {
            self.close_run()?;
            self.current_run = Some(ActiveRun::new(
                item.frequencies_hz.to_vec(),
                item.started_at,
                item.started_us,
                item.id,
            ));
        }
        self.current_run
            .as_mut()
            .expect("active run initialized")
            .add(item, settings_key, self.threshold);
        Ok(())
    }

    pub fn finish(
        mut self,
        request: &PeriodRequest,
        boundary: u64,
    ) -> Result<PeriodConclusionEnvelope, String> {
        self.close_run()?;
        let Some((session_id, stream_id, first_started_us, first_started_at)) = self.first_meta
        else {
            return Err("За период нет свипов: заключение не строится".to_owned());
        };

        let duration_seconds = (self.max_ended_us - first_started_us) as f64 / 1_000_000.0;
        let before_seconds = request
            .from_us
            .map(|b| (first_started_us - b).max(0) as f64 / 1_000_000.0);
        let after_seconds = request
            .until_us
            .map(|e| (e - self.max_ended_us).max(0) as f64 / 1_000_000.0);

        for run in &mut self.runs {
            run.period_share = if duration_seconds > 0.0 {
                run.duration_seconds / duration_seconds
            } else {
                1.0
            };
        }

        let exceeding_samples: usize = self
            .runs
            .iter()
            .map(|r| r.registered.exceeding_samples)
            .sum();
        let samples: usize = self
            .runs
            .iter()
            .map(|r| r.registered.sample_count * r.registered.bins)
            .sum();
        let runs_with_exceedance = self
            .runs
            .iter()
            .filter(|r| r.registered.exceeding_samples > 0)
            .count();

        let mut best_run_idx = 0usize;
        for idx in 1..self.runs.len() {
            if self.runs[idx].peak.level > self.runs[best_run_idx].peak.level {
                best_run_idx = idx;
            }
        }
        let best_peak = &self.runs[best_run_idx].peak;
        let peak = PeriodPeak {
            level: best_peak.level,
            frequency_hz: best_peak.frequency_hz,
            offset: best_peak.offset,
            sweep_id: best_peak.sweep_id.clone(),
            run: best_run_idx + 1,
        };

        let not_established = build_period_limits(&self.runs, before_seconds, after_seconds);
        let record_sha256 = hex_lower(&self.record_hasher.finalize());
        let source = PeriodSource {
            session_id: session_id.clone(),
            stream_id: stream_id.clone(),
            from: request.from.clone(),
            until: request.until.clone(),
            boundary,
            sweeps: self.total_sweeps,
            record_sha256,
        };
        let conditions = PeriodConditions {
            session_id,
            stream_id,
            from: request.from.clone(),
            until: request.until.clone(),
            started_at: first_started_at,
            ended_at: self.max_ended_at,
            duration_seconds,
            before_seconds,
            after_seconds,
            sweeps: self.total_sweeps,
            runs: self.runs.len(),
            boundary,
        };
        let registered = PeriodRegisteredTotal {
            threshold_dbm: self.threshold,
            comparison: "strictly_greater".to_owned(),
            exceeding_samples,
            samples,
            runs_with_exceedance,
        };
        let between_sweeps = PeriodBetweenSweeps {
            count: self.gap_count,
            total_seconds: self.gap_total_us as f64 / 1_000_000.0,
            largest: self.gap_largest.into_iter().map(|(_, _, e)| e).collect(),
        };
        let conclusion = PeriodConclusion {
            method: METHOD.to_owned(),
            source: source.clone(),
            conditions,
            runs: self.runs,
            registered,
            peak,
            between_sweeps,
            durations_seconds: request.durations_seconds.clone(),
            detection_probability: None,
            not_established,
        };
        Ok(PeriodConclusionEnvelope {
            source,
            threshold_dbm: self.threshold,
            durations_seconds: request.durations_seconds.clone(),
            conclusion,
        })
    }
}

fn probability_text(reference: &str) -> String {
    format!(
        "Вероятность обнаружения не оценивалась: расчёт сравнивает записанные уровни {reference} и не моделирует приёмник, отношение сигнал/шум и детектор."
    )
}

fn edges_text(before: Option<f64>, after: Option<f64>) -> String {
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

fn varied_places(varied: &[(usize, usize)]) -> String {
    if varied.len() > 3 {
        return plural(varied.len(), "участка", "участков", "участков");
    }
    varied
        .iter()
        .map(|&(num, count)| {
            format!(
                "участка {num} ({})",
                plural(
                    count,
                    "различный набор",
                    "различных набора",
                    "различных наборов"
                )
            )
        })
        .collect::<Vec<_>>()
        .join(" и ")
}

fn build_period_limits(
    runs: &[PeriodRun],
    before: Option<f64>,
    after: Option<f64>,
) -> Vec<PeriodDisclaimer> {
    let exceeding: usize = runs.iter().map(|r| r.registered.exceeding_samples).sum();
    let mut limits = vec![PeriodDisclaimer {
        code: "selection".to_owned(),
        text: SELECTION_TEXT.to_owned(),
    }];
    for &(code, text) in &LIMITS {
        limits.push(PeriodDisclaimer {
            code: code.to_owned(),
            text: if code == "probability" {
                probability_text("с одним порогом")
            } else {
                text.to_owned()
            },
        });
    }
    if exceeding > 0 {
        limits.push(PeriodDisclaimer {
            code: "identification".to_owned(),
            text: IDENTIFICATION_TEXT.to_owned(),
        });
    }
    if before.is_some_and(|b| b > 0.0) || after.is_some_and(|a| a > 0.0) {
        limits.push(PeriodDisclaimer {
            code: "period_edges".to_owned(),
            text: format!(
                "Период задан шире записи: {} свипов потока в архиве нет, наблюдение в это время не оценивалось.",
                edges_text(before, after)
            ),
        });
    }
    if runs.len() > 1 {
        limits.push(PeriodDisclaimer {
            code: "several_runs".to_owned(),
            text: RUNS_TEXT.to_owned(),
        });
    }
    let varied: Vec<(usize, usize)> = runs
        .iter()
        .enumerate()
        .filter_map(|(idx, r)| (r.settings_variants > 1).then_some((idx + 1, r.settings_variants)))
        .collect();
    if !varied.is_empty() {
        limits.push(PeriodDisclaimer {
            code: "different_settings".to_owned(),
            text: format!(
                "Настройки свипа различаются внутри {}: уровни сравнивались с одним порогом при разных условиях измерения.",
                varied_places(&varied)
            ),
        });
    }
    limits
}

// --- Character-exact Russian text rendering (`period_conclusion.render_period`) ---

fn period_text(c: &PeriodConditions) -> String {
    match (&c.from, &c.until) {
        (Some(s), Some(u)) => format!("Период задан с {s} по {u}."),
        (Some(s), None) => format!("Период задан с {s}, конец не ограничен."),
        (None, Some(u)) => format!("Период задан до {u}, начало не ограничено."),
        (None, None) => {
            "Период не ограничен: входят все свипы потока, записанные в архив.".to_owned()
        }
    }
}

fn conditions_text(c: &PeriodConditions) -> String {
    format!(
        "Условия. Сеанс {}, поток {}. {} Свипы записаны с {} по {}, {} с: {} в {} с постоянной сеткой частот; учтены свипы, поступившие в архив с порядковым номером не больше {}. Уровни в dBm. Каждая частота сетки измерена по одному разу за свип.",
        shown(&c.session_id),
        shown(&c.stream_id),
        period_text(c),
        c.started_at,
        c.ended_at,
        decimal_text(c.duration_seconds),
        plural(c.sweeps, "свип", "свипа", "свипов"),
        plural(c.runs, "участке", "участках", "участках"),
        c.boundary,
    )
}

fn run_found_text(run: &PeriodRun) -> String {
    let reg = &run.registered;
    let head = format!(
        "По порогу {} dBm (строго выше) ",
        decimal_text(reg.threshold_dbm)
    );
    let total = reg.sample_count * reg.bins;
    let scale = format!(
        "{} × {}",
        plural(reg.sample_count, "свип", "свипа", "свипов"),
        plural(
            reg.bins,
            "частотный отсчёт",
            "частотных отсчёта",
            "частотных отсчётов"
        ),
    );
    let exceeding = reg.exceeding_samples;
    if exceeding == 0 {
        return format!(
            "{head}превышений не зарегистрировано: все {} ({scale}) не выше порога. Это не означает отсутствия устройств.",
            plural(total, "отсчёт", "отсчёта", "отсчётов"),
        );
    }
    let listed = reg
        .top_bins
        .iter()
        .map(|entry| {
            format!(
                "{} — {} из {}",
                frequency_text(entry.frequency_hz),
                entry.exceeding,
                entry.samples
            )
        })
        .collect::<Vec<_>>()
        .join(", ");
    let places = reg.bins_with_exceedance;
    let where_str = if is_one(places) {
        "частотном отсчёте".to_owned()
    } else {
        format!("{places} частотных отсчётах")
    };
    let more = if places > reg.top_bins.len() {
        "; полный список — в артефакте заключения (--json)"
    } else {
        ""
    };
    let verb = if is_one(exceeding) {
        "зарегистрирован"
    } else {
        "зарегистрировано"
    };
    format!(
        "{head}{verb} {} из {total} ({scale}) — в {where_str} из {}: {listed}{more}.",
        plural(exceeding, "отсчёт", "отсчёта", "отсчётов"),
        reg.bins,
    )
}

pub fn timing_text(timing: &TimingBlock, scope: (&str, &str), explain: bool) -> String {
    let mut lines = vec!["Границы по времени.".to_owned()];
    let Some(shortest) = timing.shortest_covering_seconds else {
        let msg = if timing.cycle_count == 0 {
            format!(
                "В {} один свип, циклов обзора нет: границы по времени не оцениваются.",
                scope.0
            )
        } else {
            format!(
                "Все свипы {} начались одновременно: циклы обзора длятся 0 с, границы по времени не оцениваются.",
                scope.1
            )
        };
        lines.push(msg);
        return lines.join(" ");
    };
    if explain && timing.bounds.iter().any(|row| row.at_least != row.at_most) {
        lines.push(
            "Для непрерывной передачи на одной частоте сетки, которая начинается в случайный момент времени, — при какой доле моментов начала передача совпадает по времени с отсчётом своей частоты. Нижняя граница верна при любом порядке обзора, верхняя — если весь свип считать временем на частоте."
                .to_owned(),
        );
    }
    for (idx, row) in timing.bounds.iter().enumerate() {
        let lower = row.at_least.unwrap_or(0.0);
        let upper = row.at_most.unwrap_or(0.0);
        let share = if lower == upper {
            format!("ровно при {}", percent_text(lower))
        } else {
            format!(
                "не менее чем при {}, не более чем при {}",
                percent_text_rounded(lower, PercentRounding::Floor),
                percent_text_rounded(upper, PercentRounding::Ceiling),
            )
        };
        let sep = if idx + 1 < timing.bounds.len() {
            ";"
        } else {
            "."
        };
        lines.push(format!(
            "- длительность {} с — {share}{sep}",
            decimal_text(row.seconds)
        ));
    }
    lines.push(format!(
        "Передача длительностью не менее {} с совпадает с отсчётом при любом моменте начала; передача короче могла пройти между отсчётами.",
        decimal_text(shortest),
    ));
    if let Some(bmax) = timing.blind_max_seconds
        && bmax > 0.0
    {
        let bmed = timing.blind_median_seconds.unwrap_or(0.0);
        lines.push(format!(
            "Слепое время циклов (возврат без времени свипа): медиана {} с, наибольшее {} с.",
            decimal_text(bmed),
            decimal_text(bmax),
        ));
    } else {
        lines.push("Слепого времени нет: время каждого цикла проходит под свипом.".to_owned());
    }
    lines.push(
        "Совпадение по времени с отсчётом не означает обнаружения: оно зависит от уровня сигнала и детектора."
            .to_owned(),
    );
    lines.join("\n")
}

fn run_text(number: usize, run: &PeriodRun, several: bool) -> Vec<String> {
    let settings = if run.settings_variants == 1 {
        "одинаковы во всех свипах".to_owned()
    } else {
        format!(
            "различаются: {}",
            plural(
                run.settings_variants,
                "различный набор",
                "различных набора",
                "различных наборов"
            )
        )
    };
    let share = if several {
        format!(" ({} времени периода)", percent_text(run.period_share))
    } else {
        String::new()
    };
    vec![
        format!(
            "Участок {number}: с {} по {}, {} с{share}; диапазон {}–{}, {}, {}; настройки свипа {settings}.",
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
        ),
        format!(
            "{} Наибольший уровень на участке: {} dBm на частоте {}, свип {}.",
            run_found_text(run),
            decimal_text(run.peak.level),
            frequency_text(run.peak.frequency_hz),
            shown(&run.peak.sweep_id),
        ),
        timing_text(&run.timing, ("участке", "участка"), number == 1),
    ]
}

fn total_text(conclusion: &PeriodConclusion) -> String {
    let reg = &conclusion.registered;
    let head = format!(
        "Зарегистрированное за период. По порогу {} dBm (строго выше) ",
        decimal_text(reg.threshold_dbm)
    );
    if reg.exceeding_samples == 0 {
        return format!(
            "{head}превышений не зарегистрировано: все {} не выше порога. Это не означает отсутствия устройств.",
            plural(reg.samples, "отсчёт", "отсчёта", "отсчётов"),
        );
    }
    let verb = if is_one(reg.exceeding_samples) {
        "зарегистрирован"
    } else {
        "зарегистрировано"
    };
    format!(
        "{head}{verb} {} из {} — в {} из {}; частоты и числа — в участках выше.",
        plural(reg.exceeding_samples, "отсчёт", "отсчёта", "отсчётов"),
        reg.samples,
        plural(reg.runs_with_exceedance, "участке", "участках", "участках"),
        conclusion.runs.len(),
    )
}

fn between_text(between: &PeriodBetweenSweeps) -> String {
    if between.count == 0 {
        return "Промежутки между свипами. В периоде один свип: промежутков между свипами нет."
            .to_owned();
    }
    let head = format!(
        "Промежутки между свипами. Всего {} с за {} между свипами",
        decimal_text(between.total_seconds),
        plural(between.count, "переход", "перехода", "переходов"),
    );
    if between.largest.is_empty() {
        return format!("{head}: каждый следующий свип начался не позднее конца предыдущего.");
    }
    let listed = between
        .largest
        .iter()
        .map(|entry| {
            format!(
                "с {} по {} ({} с) между свипами {} и {}",
                entry.from,
                entry.until,
                decimal_text(entry.seconds),
                shown(&entry.after_sweep_id),
                shown(&entry.before_sweep_id),
            )
        })
        .collect::<Vec<_>>()
        .join("; ");
    format!("{head}. Наибольшие ({}): {listed}.", between.largest.len())
}

pub fn render_period(conclusion: &PeriodConclusion) -> String {
    let several = conclusion.runs.len() > 1;
    let mut lines = vec![
        "Заключение за период по архиву сеанса".to_owned(),
        String::new(),
        "Описывает условия наблюдения за период и то, что в нём зарегистрировано, по свипам, которые поток записал в архив. Это не заключение об отсутствии устройств.".to_owned(),
        String::new(),
        conditions_text(&conclusion.conditions),
        String::new(),
    ];
    for (idx, run) in conclusion.runs.iter().take(MAX_SHOWN_RUNS).enumerate() {
        lines.extend(run_text(idx + 1, run, several));
        lines.push(String::new());
    }
    if conclusion.runs.len() > MAX_SHOWN_RUNS {
        let hidden = conclusion.runs.len() - MAX_SHOWN_RUNS;
        lines.push(format!(
            "Ещё {} не показаны; их данные — в артефакте заключения (--json).",
            plural(hidden, "участок", "участка", "участков"),
        ));
        lines.push(String::new());
    }
    lines.push(format!(
        "{} Наибольший уровень за период: {} dBm на частоте {}, свип {}, участок {}.",
        total_text(conclusion),
        decimal_text(conclusion.peak.level),
        frequency_text(conclusion.peak.frequency_hz),
        shown(&conclusion.peak.sweep_id),
        conclusion.peak.run,
    ));
    lines.push(String::new());
    lines.push(between_text(&conclusion.between_sweeps));
    lines.push(String::new());
    lines.push("Что этим не доказано.".to_owned());
    for entry in &conclusion.not_established {
        lines.push(format!("- {}", entry.text));
    }
    lines.push(String::new());
    lines.join("\n")
}

pub fn export_period_text(envelope: &PeriodConclusionEnvelope) -> String {
    format!(
        "{}Источник: архив сеанса, {}, SHA-256 записи: {}.\n",
        render_period(&envelope.conclusion),
        plural(envelope.source.sweeps, "свип", "свипа", "свипов"),
        envelope.source.record_sha256,
    )
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::journal::{parse_python_utc, sweep_row_digest};
    use serde_json::json;

    const DOCUMENTED_EXAMPLE: &str = "\
Заключение за период по архиву сеанса

Описывает условия наблюдения за период и то, что в нём зарегистрировано, по свипам, которые поток записал в архив. Это не заключение об отсутствии устройств.

Условия. Сеанс \"session\", поток \"stream\". Период не ограничен: входят все свипы потока, записанные в архив. Свипы записаны с 2026-12-07T08:00:00Z по 2026-12-07T08:00:31.500000Z, 31.5 с: 12 свипов в 2 участках с постоянной сеткой частот; учтены свипы, поступившие в архив с порядковым номером не больше 12. Уровни в dBm. Каждая частота сетки измерена по одному разу за свип.

Участок 1: с 2026-12-07T08:00:00Z по 2026-12-07T08:00:05.500000Z, 5.5 с (17.46 % времени периода); диапазон 100 МГц–100.2 МГц, 3 частотных отсчёта, 6 свипов; настройки свипа одинаковы во всех свипах.
По порогу -80 dBm (строго выше) зарегистрирован 1 отсчёт из 18 (6 свипов × 3 частотных отсчёта) — в частотном отсчёте из 3: 100.1 МГц — 1 из 6. Наибольший уровень на участке: -70 dBm на частоте 100.1 МГц, свип \"sweep-003\".
Границы по времени.
Для непрерывной передачи на одной частоте сетки, которая начинается в случайный момент времени, — при какой доле моментов начала передача совпадает по времени с отсчётом своей частоты. Нижняя граница верна при любом порядке обзора, верхняя — если весь свип считать временем на частоте.
- длительность 1 с — не менее чем при 50 %, не более чем при 100 %.
Передача длительностью не менее 1.5 с совпадает с отсчётом при любом моменте начала; передача короче могла пройти между отсчётами.
Слепое время циклов (возврат без времени свипа): медиана 0.5 с, наибольшее 0.5 с.
Совпадение по времени с отсчётом не означает обнаружения: оно зависит от уровня сигнала и детектора.

Участок 2: с 2026-12-07T08:00:26Z по 2026-12-07T08:00:31.500000Z, 5.5 с (17.46 % времени периода); диапазон 433.92 МГц–433.94 МГц, 3 частотных отсчёта, 6 свипов; настройки свипа одинаковы во всех свипах.
По порогу -80 dBm (строго выше) превышений не зарегистрировано: все 18 отсчётов (6 свипов × 3 частотных отсчёта) не выше порога. Это не означает отсутствия устройств. Наибольший уровень на участке: -90 dBm на частоте 433.92 МГц, свип \"sweep-006\".
Границы по времени.
- длительность 1 с — не менее чем при 50 %, не более чем при 100 %.
Передача длительностью не менее 1.5 с совпадает с отсчётом при любом моменте начала; передача короче могла пройти между отсчётами.
Слепое время циклов (возврат без времени свипа): медиана 0.5 с, наибольшее 0.5 с.
Совпадение по времени с отсчётом не означает обнаружения: оно зависит от уровня сигнала и детектора.

Зарегистрированное за период. По порогу -80 dBm (строго выше) зарегистрирован 1 отсчёт из 36 — в 1 участке из 2; частоты и числа — в участках выше. Наибольший уровень за период: -70 dBm на частоте 100.1 МГц, свип \"sweep-003\", участок 1.

Промежутки между свипами. Всего 25.5 с за 11 переходов между свипами. Наибольшие (5): с 2026-12-07T08:00:05.500000Z по 2026-12-07T08:00:26Z (20.5 с) между свипами \"sweep-005\" и \"sweep-006\"; с 2026-12-07T08:00:00.500000Z по 2026-12-07T08:00:01Z (0.5 с) между свипами \"sweep-000\" и \"sweep-001\"; с 2026-12-07T08:00:01.500000Z по 2026-12-07T08:00:02Z (0.5 с) между свипами \"sweep-001\" и \"sweep-002\"; с 2026-12-07T08:00:02.500000Z по 2026-12-07T08:00:03Z (0.5 с) между свипами \"sweep-002\" и \"sweep-003\"; с 2026-12-07T08:00:03.500000Z по 2026-12-07T08:00:04Z (0.5 с) между свипами \"sweep-003\" и \"sweep-004\".

Что этим не доказано.
- Заключение относится к свипам, записанным в архив к моменту чтения: свипы периода, поступившие позднее, в него не входили.
- «Не обнаружено» не означает «отсутствует»: молчащий или редко передающий передатчик, проводной, оптический или инфракрасный канал и экранированная техника могли не дать измеримого события.
- Вероятность обнаружения не оценивалась: расчёт сравнивает записанные уровни с одним порогом и не моделирует приёмник, отношение сигнал/шум и детектор.
- Активный передатчик мог остаться незамеченным из-за антенны, поляризации, удалённости, недостаточного динамического диапазона или сильного соседнего сигнала.
- Оценки даны для одной частоты сетки: время на частоте, скачки частоты и сигналы шире шага сетки не моделировались.
- Превышение порога — не опознание источника: зарегистрированный сигнал может быть и легальным, и сторонним; отождествление здесь не выполняется.
- Границы по времени посчитаны отдельно для каждого участка и только по его свипам: в остальное время периода частота участка могла наблюдаться лишь другими участками, если их сетка её покрывает, и это в расчёт не входит.
Источник: архив сеанса, 12 свипов, SHA-256 записи: b33e2e0df190fa6e10da8b94b25bb714c3ea53dae5e5bccf68b47f42b7530c7f.
";

    #[test]
    fn renders_documented_example_and_sha256_bit_for_bit() {
        let base_us = parse_python_utc("2026-12-07T08:00:00Z", "base").unwrap().0;
        let first_grid = [100_000_000_i64, 100_100_000, 100_200_000];
        let second_grid = [433_920_000_i64, 433_930_000, 433_940_000];
        let req = validate_period_request(&json!({
            "threshold_dbm": -80,
            "durations_seconds": [1.0]
        }))
        .unwrap();
        let mut builder = PeriodBuilder::new(req.threshold_dbm, req.durations_seconds.clone());

        for number in 0..12_usize {
            let id = format!("sweep-{number:03}");
            let start_sec = if number < 6 { number } else { number + 20 };
            let s_us = base_us + (start_sec as i64) * 1_000_000;
            let e_us = s_us + 500_000;
            let raw_s = format!("2026-12-07T08:00:{start_sec:02}.000000Z");
            let raw_e = format!("2026-12-07T08:00:{start_sec:02}.500000Z");
            let (_, can_s) = parse_python_utc(&raw_s, "s").unwrap();
            let (_, can_e) = parse_python_utc(&raw_e, "e").unwrap();
            let (grid, freq_json, levels, levels_json) = if number < 6 {
                let lvls = if number == 3 {
                    [-95.0, -70.0, -97.0]
                } else {
                    [-95.0, -96.0, -97.0]
                };
                let l_json = if number == 3 {
                    "[-95.0,-70.0,-97.0]"
                } else {
                    "[-95.0,-96.0,-97.0]"
                };
                (
                    &first_grid[..],
                    "[100000000,100100000,100200000]",
                    lvls,
                    l_json,
                )
            } else {
                (
                    &second_grid[..],
                    "[433920000,433930000,433940000]",
                    [-90.0, -91.0, -92.0],
                    "[-90.0,-91.0,-92.0]",
                )
            };
            let settings_json =
                format!(r#"{{"adapter":"simulator","rbw_hz":10000,"sequence":{number}}}"#);
            let settings_val: Value = serde_json::from_str(&settings_json).unwrap();
            let digest = sweep_row_digest(&[
                &id,
                "session",
                "stream",
                &raw_s,
                &raw_e,
                freq_json,
                levels_json,
                "dBm",
                &settings_json,
            ]);
            builder
                .add(&PeriodSweepInput {
                    id: &id,
                    session_id: "session",
                    stream_id: "stream",
                    started_us: s_us,
                    started_at: &can_s,
                    ended_us: e_us,
                    ended_at: &can_e,
                    frequencies_hz: grid,
                    levels: &levels,
                    settings: &settings_val,
                    sha256: digest,
                })
                .unwrap();
        }

        let envelope = builder.finish(&req, 12).unwrap();
        assert_eq!(
            envelope.source.record_sha256,
            "b33e2e0df190fa6e10da8b94b25bb714c3ea53dae5e5bccf68b47f42b7530c7f"
        );
        assert_eq!(export_period_text(&envelope), DOCUMENTED_EXAMPLE);
    }

    #[test]
    fn validates_period_requests_and_rejects_malformed_settings() {
        assert!(validate_period_request(&json!([])).is_err());
        assert!(validate_period_request(&json!({})).is_err());
        assert!(
            validate_period_request(&json!({
                "threshold_dbm": null,
                "durations_seconds": [1.0]
            }))
            .is_err()
        );
        assert!(
            validate_period_request(&json!({
                "threshold_dbm": true,
                "durations_seconds": [1.0]
            }))
            .is_err()
        );
        assert!(
            validate_period_request(&json!({
                "threshold_dbm": -80,
                "durations_seconds": [1.0, 1.0]
            }))
            .is_err()
        );
        assert!(
            validate_period_request(&json!({
                "threshold_dbm": -80,
                "durations_seconds": [1.0],
                "unknown": 1
            }))
            .is_err()
        );
        let ok = validate_period_request(&json!({
            "stream_id": "s-1",
            "from": "2026-12-07T11:00:00+03:00",
            "until": "2026-12-07T08:01:00Z",
            "threshold_dbm": -80,
            "durations_seconds": [2.0, 0.5]
        }))
        .unwrap();
        assert_eq!(ok.from.as_deref(), Some("2026-12-07T08:00:00Z"));
        assert_eq!(ok.durations_seconds, vec![0.5, 2.0]);

        // Metadata keys may contain null, but non-metadata keys cannot contain null and cannot be empty.
        assert!(
            acquisition_settings_key(
                &json!({"rbw_hz": 10000, "measurement_qualification": {"reason": null}}),
                "s1"
            )
            .is_ok()
        );
        assert!(acquisition_settings_key(&json!({"sequence": 1}), "s1").is_err());
        assert!(acquisition_settings_key(&json!({"rbw_hz": null}), "s1").is_err());
    }
}
