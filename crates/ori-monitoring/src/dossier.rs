//! Pure Rust bit-exact port of `radioinspector.candidate_dossier` (`archive_candidate_dossier`)
//! and `radioinspector.dossier_export` (`openradioinspector-candidate-dossier` v1).
//!
//! Collects over a bounded read-only archive period how often one candidate grid frequency was
//! measured, how often its level strictly exceeded a threshold, how consecutive exceedances
//! group into episodes (split by non-exceeding sweeps or record continuity breaks), episode
//! widths and repetition intervals, and character-exact Russian reports with explicit
//! disclaimers (`"не обнаружено" ≠ "отсутствует"`, never identifying a transmitter).

use crate::conclusion::{IDENTIFICATION_TEXT, LIMITS};
use crate::journal::{
    BREAK_FACTOR, MAX_GAP_MICROSECONDS, OPTION_TEXT, RULE_TEXT, decimal_text, frequency_text,
    gap_microseconds, hex_lower, percent_text, period_bounds, plural, shown,
};
use crate::period::{MAX_STREAM_ID_CHARS, PeriodSweepInput, acquisition_settings_key};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use sha2::{Digest, Sha256};
use std::collections::HashSet;

pub const METHOD: &str = "archive_candidate_dossier";
pub const ARTIFACT_FORMAT: &str = "openradioinspector-candidate-dossier";
pub const ARTIFACT_FORMAT_VERSION: u64 = 1;

pub const MAX_FREQUENCY_HZ: i64 = 9_007_199_254_740_991;
pub const MAX_KEPT_EPISODES: usize = 1_000;
pub const MAX_SHOWN_EPISODES: usize = 20;
pub const TOLERANCE_PERCENT: i64 = 10;

pub const FREQUENCY_TEXT: &str =
    "Частота кандидата должна быть целым числом герц от 0 до 9 007 199 254 740 991";
pub const NO_THRESHOLD: &str = "Для карточки кандидата нужен порог dBm";
const SELECTION_TEXT: &str = "Заключение относится к свипам, записанным в архив к моменту чтения: свипы периода, поступившие позднее, в него не входили.";
pub const EPISODE_DURATION_TEXT: &str = "Длительность эпизода — от начала первого свипа с превышением до конца последнего: передача могла быть короче. Передачи короче промежутка между отсчётами этой частоты могли пройти незамеченными, их число не оценивается.";
pub const WIDTH_TEXT: &str = "Ширина посчитана по отсчётам сетки строго выше того же порога рядом с частотой: уже шага сетки не различается, слабые края и излучение за краями сетки не видны.";

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct DossierRequest {
    pub stream_id: Option<String>,
    pub from: Option<String>,
    pub from_us: Option<i64>,
    pub until: Option<String>,
    pub until_us: Option<i64>,
    pub frequency_hz: i64,
    pub threshold_dbm: f64,
    pub max_gap_seconds: Option<f64>,
    pub max_gap_us: Option<i64>,
}

pub fn validate_frequency_value(value: &Value) -> Result<i64, String> {
    if value.is_boolean() {
        return Err(FREQUENCY_TEXT.to_owned());
    }
    let raw = serde_json::to_string(value).map_err(|_| FREQUENCY_TEXT.to_owned())?;
    if raw.contains(['.', 'e', 'E']) {
        return Err(FREQUENCY_TEXT.to_owned());
    }
    let Some(hz) = value.as_i64() else {
        return Err(FREQUENCY_TEXT.to_owned());
    };
    if !(0..=MAX_FREQUENCY_HZ).contains(&hz) {
        return Err(FREQUENCY_TEXT.to_owned());
    }
    Ok(hz)
}

pub fn validate_dossier_request(payload: &Value) -> Result<DossierRequest, String> {
    let Some(obj) = payload.as_object() else {
        return Err("Некорректный запрос карточки кандидата".to_owned());
    };
    for key in obj.keys() {
        if !matches!(
            key.as_str(),
            "stream_id" | "from" | "until" | "frequency_hz" | "threshold_dbm" | "max_gap_seconds"
        ) {
            return Err(
                "Запрос карточки кандидата принимает frequency_hz, threshold_dbm и необязательные stream_id, from, until, max_gap_seconds"
                    .to_owned(),
            );
        }
    }
    let Some(freq_val) = obj.get("frequency_hz") else {
        return Err(
            "Запрос карточки кандидата принимает frequency_hz, threshold_dbm и необязательные stream_id, from, until, max_gap_seconds"
                .to_owned(),
        );
    };
    let Some(thr_val) = obj.get("threshold_dbm") else {
        return Err(
            "Запрос карточки кандидата принимает frequency_hz, threshold_dbm и необязательные stream_id, from, until, max_gap_seconds"
                .to_owned(),
        );
    };
    let frequency_hz = validate_frequency_value(freq_val)?;
    if thr_val.is_null() {
        return Err(NO_THRESHOLD.to_owned());
    }
    if thr_val.is_boolean() {
        return Err("Порог должен быть конечным числом dBm".to_owned());
    }
    let Some(threshold_dbm) = thr_val.as_f64().filter(|v| v.is_finite()) else {
        return Err("Порог должен быть конечным числом dBm".to_owned());
    };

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

    let (max_gap_seconds, max_gap_us) = match obj.get("max_gap_seconds") {
        None | Some(Value::Null) => (None, None),
        Some(Value::Bool(_)) => {
            return Err("Порог разрыва задаётся одним числом в секундах".to_owned());
        }
        Some(Value::Number(num)) => {
            let val = num
                .as_f64()
                .ok_or_else(|| "Порог разрыва должен быть числом больше нуля".to_owned())?;
            let us = gap_microseconds(val)?;
            if us > MAX_GAP_MICROSECONDS {
                return Err("Порог разрыва превышает допустимый предел".to_owned());
            }
            let normalized = if val == 0.0 { 0.0 } else { val };
            (Some(normalized), Some(us))
        }
        _ => return Err("Порог разрыва задаётся одним числом в секундах".to_owned()),
    };

    Ok(DossierRequest {
        stream_id,
        from: begin.as_ref().map(|(_, s)| s.clone()),
        from_us: begin.map(|(us, _)| us),
        until: end.as_ref().map(|(_, s)| s.clone()),
        until_us: end.map(|(us, _)| us),
        frequency_hz,
        threshold_dbm,
        max_gap_seconds,
        max_gap_us,
    })
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct DossierSource {
    pub session_id: String,
    pub stream_id: String,
    pub from: Option<String>,
    pub until: Option<String>,
    pub boundary: u64,
    pub sweeps: usize,
    pub frequency_hz: i64,
    pub record_sha256: String,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct DossierConditions {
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
    pub frequency_hz: i64,
    pub threshold_dbm: f64,
    pub comparison: String,
    pub median_cycle_seconds: Option<f64>,
    pub break_threshold_seconds: Option<f64>,
    pub threshold_from: String,
    pub covering_sweeps: usize,
    pub settings_variants: usize,
    pub breaks: usize,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct DossierLevels {
    pub exceeding_sweeps: usize,
    pub min: f64,
    pub median: f64,
    pub max: f64,
    pub max_sweep_id: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct DossierEpisodeWidth {
    pub bins: usize,
    pub min_hz: i64,
    pub max_hz: i64,
    pub sweep_id: String,
    pub reaches_edge: bool,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct DossierEpisodeEntry {
    pub from: String,
    pub until: String,
    pub seconds: f64,
    pub sweeps: usize,
    pub first_sweep_id: String,
    pub last_sweep_id: String,
    pub min_level: f64,
    pub max_level: f64,
    pub peak_sweep_id: String,
    pub width: DossierEpisodeWidth,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct DossierEpisodes {
    pub count: usize,
    pub total_seconds: f64,
    pub single_sweep: usize,
    pub kept: usize,
    pub list: Vec<DossierEpisodeEntry>,
    pub share: f64,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct DossierSchedule {
    pub intervals: usize,
    pub min_seconds: f64,
    pub median_seconds: f64,
    pub max_seconds: f64,
    pub irregular: usize,
    pub tolerance_percent: i64,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct DossierDisclaimer {
    pub code: String,
    pub text: String,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct CandidateDossier {
    pub method: String,
    pub source: DossierSource,
    pub conditions: DossierConditions,
    pub levels: Option<DossierLevels>,
    pub episodes: DossierEpisodes,
    pub schedule: Option<DossierSchedule>,
    pub not_established: Vec<DossierDisclaimer>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct CandidateDossierEnvelope {
    pub source: DossierSource,
    pub frequency_hz: i64,
    pub threshold_dbm: f64,
    pub max_gap_seconds: Option<f64>,
    pub dossier: CandidateDossier,
}

#[derive(Debug, Clone, Copy)]
struct SweepWidth {
    bins: usize,
    min_hz: i64,
    max_hz: i64,
    reaches_edge: bool,
}

fn measure_width(grid: &[i64], levels: &[f64], offset: usize, threshold: f64) -> SweepWidth {
    let mut low = offset;
    let mut high = offset;
    while low > 0 && levels[low - 1] > threshold {
        low -= 1;
    }
    while high + 1 < levels.len() && levels[high + 1] > threshold {
        high += 1;
    }
    SweepWidth {
        bins: high - low + 1,
        min_hz: grid[low],
        max_hz: grid[high],
        reaches_edge: low == 0 || high + 1 == levels.len(),
    }
}

#[derive(Debug, Clone)]
struct DossierRow {
    started_us: i64,
    ended_us: i64,
    id: String,
    level: Option<f64>,
    width: Option<SweepWidth>,
    started_str: String,
    ended_str: String,
}

fn safe_float_median(values: &[f64]) -> f64 {
    let mut ordered = values.to_vec();
    // Preserve relative order of -0.0 and +0.0 just like Python's stable Timsort.
    ordered.sort_by(|a, b| {
        if *a == 0.0 && *b == 0.0 {
            std::cmp::Ordering::Equal
        } else {
            a.total_cmp(b)
        }
    });
    let mid = ordered.len() / 2;
    if ordered.len() % 2 == 1 {
        ordered[mid]
    } else {
        let low = ordered[mid - 1];
        let high = ordered[mid];
        if low.abs().max(high.abs()) > f64::MAX / 2.0 {
            low / 2.0 + high / 2.0
        } else {
            (low + high) / 2.0
        }
    }
}

pub struct DossierBuilder {
    frequency_hz: i64,
    threshold_dbm: f64,
    first_meta: Option<(String, String, i64, String)>, // (session_id, stream_id, started_us, started_at)
    max_ended_us: i64,
    max_ended_at: String,
    total_sweeps: usize,
    record_hasher: Sha256,
    covering_sweeps: usize,
    settings_variants: HashSet<String>,
    last_grid: Vec<i64>,
    last_offset: Option<usize>,
    has_last_grid: bool,
    rows: Vec<DossierRow>,
}

impl DossierBuilder {
    pub fn new(frequency_hz: i64, threshold_dbm: f64) -> Self {
        Self {
            frequency_hz,
            threshold_dbm,
            first_meta: None,
            max_ended_us: 0,
            max_ended_at: String::new(),
            total_sweeps: 0,
            record_hasher: Sha256::new(),
            covering_sweeps: 0,
            settings_variants: HashSet::new(),
            last_grid: Vec::new(),
            last_offset: None,
            has_last_grid: false,
            rows: Vec::new(),
        }
    }

    pub fn add(&mut self, item: &PeriodSweepInput<'_>) -> Result<(), String> {
        if let Some(prev) = self.rows.last()
            && (item.started_us, item.id.as_bytes()) <= (prev.started_us, prev.id.as_bytes())
        {
            return Err("Свипы периода должны идти в порядке времени начала".to_owned());
        }
        if let Some((ref sess, ref strm, _, _)) = self.first_meta {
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
        self.record_hasher.update(item.sha256);
        self.total_sweeps += 1;

        let settings_key = acquisition_settings_key(item.settings, item.id)?;

        let offset = if self.has_last_grid && self.last_grid == item.frequencies_hz {
            self.last_offset
        } else {
            let pos = item
                .frequencies_hz
                .partition_point(|&hz| hz < self.frequency_hz);
            let found = (pos < item.frequencies_hz.len()
                && item.frequencies_hz[pos] == self.frequency_hz)
                .then_some(pos);
            self.last_grid.clear();
            self.last_grid.extend_from_slice(item.frequencies_hz);
            self.last_offset = found;
            self.has_last_grid = true;
            found
        };

        let mut level = None;
        let mut width = None;
        if let Some(idx) = offset {
            self.settings_variants.insert(settings_key);
            self.covering_sweeps += 1;
            let lv = item.levels[idx];
            if lv > self.threshold_dbm {
                level = Some(lv);
                width = Some(measure_width(
                    item.frequencies_hz,
                    item.levels,
                    idx,
                    self.threshold_dbm,
                ));
            }
        }

        self.rows.push(DossierRow {
            started_us: item.started_us,
            ended_us: item.ended_us,
            id: item.id.to_owned(),
            level,
            width,
            started_str: item.started_at.to_owned(),
            ended_str: item.ended_at.to_owned(),
        });
        Ok(())
    }

    pub fn finish(
        self,
        request: &DossierRequest,
        boundary: u64,
    ) -> Result<CandidateDossierEnvelope, String> {
        let Some((session_id, stream_id, first_started_us, first_started_at)) = self.first_meta
        else {
            return Err("За период нет свипов: карточка не строится".to_owned());
        };
        if self.covering_sweeps == 0 {
            return Err(format!(
                "Частота {} Гц не является отсчётом сетки ни одного свипа периода: задайте частоту отсчёта — их перечисляют заключение за период и события по порогу",
                self.frequency_hz
            ));
        }

        let duration_us = self.max_ended_us - first_started_us;
        let duration_seconds = (duration_us as f64) / 1_000_000.0;
        let before_seconds = request
            .from_us
            .map(|b_us| ((first_started_us - b_us).max(0) as f64) / 1_000_000.0);
        let after_seconds = request
            .until_us
            .map(|e_us| ((e_us - self.max_ended_us).max(0) as f64) / 1_000_000.0);

        // Median cycle in half-microseconds (2 * middle) so even-count odd sums retain exact 0.5 us.
        let mut cycles: Vec<i64> = self
            .rows
            .windows(2)
            .map(|w| w[1].started_us - w[0].started_us)
            .collect();
        let (middle_half_us, median_cycle_seconds) = if cycles.is_empty() {
            (None, None)
        } else {
            cycles.sort_unstable();
            let n = cycles.len();
            if n % 2 == 1 {
                let m = cycles[n / 2];
                (Some(i128::from(m) * 2), Some((m as f64) / 1_000_000.0))
            } else {
                let sum = i128::from(cycles[n / 2 - 1]) + i128::from(cycles[n / 2]);
                let middle_f64 = (sum as f64) / 2.0;
                (Some(sum), Some(middle_f64 / 1_000_000.0))
            }
        };

        let (limit_half_us, break_threshold_seconds, threshold_from) =
            if let Some(opt_us) = request.max_gap_us {
                (
                    Some(i128::from(opt_us) * 2),
                    Some((opt_us as f64) / 1_000_000.0),
                    "option",
                )
            } else if let Some(mid_half) = middle_half_us {
                let lim_half = i128::from(BREAK_FACTOR) * mid_half;
                let middle_f64 = (mid_half as f64) / 2.0;
                let lim_f64 = (BREAK_FACTOR as f64) * middle_f64;
                (Some(lim_half), Some(lim_f64 / 1_000_000.0), "median_cycle")
            } else {
                (None, None, "none")
            };

        let mut episode_count = 0usize;
        let mut total_episode_us: i128 = 0;
        let mut single_sweep = 0usize;
        let mut breaks = 0usize;
        let mut all_levels: Vec<f64> = Vec::new();
        let mut starts: Vec<i64> = Vec::new();
        let mut overall_peak: Option<(f64, String)> = None;
        // Kept longest episodes: (micros, -position, entry), sorted descending at most MAX_KEPT_EPISODES.
        let mut kept: Vec<(i64, isize, DossierEpisodeEntry)> = Vec::new();

        let close_run =
            |run: &[&DossierRow],
             episode_count: &mut usize,
             total_episode_us: &mut i128,
             single_sweep: &mut usize,
             all_levels: &mut Vec<f64>,
             starts: &mut Vec<i64>,
             overall_peak: &mut Option<(f64, String)>,
             kept: &mut Vec<(i64, isize, DossierEpisodeEntry)>| {
                if run.is_empty() {
                    return;
                }
                let first = run[0];
                let last = run[run.len() - 1];
                let mut end_row = first;
                let mut peak_row = first;
                let mut widest_row = first;
                let mut min_lv = first.level.expect("exceedance run row must have level");
                for &row in run {
                    let lv = row.level.expect("exceedance run row must have level");
                    all_levels.push(lv);
                    if lv < min_lv {
                        min_lv = lv;
                    }
                    if row.ended_us > end_row.ended_us {
                        end_row = row;
                    }
                    if lv > peak_row.level.expect("peak row must have level") {
                        peak_row = row;
                    }
                    if row.width.expect("exceedance run row must have width").bins
                        > widest_row.width.expect("widest row must have width").bins
                    {
                        widest_row = row;
                    }
                }
                let micros = end_row.ended_us - first.started_us;
                let position = *episode_count;
                *episode_count += 1;
                *total_episode_us += i128::from(micros);
                if run.len() == 1 {
                    *single_sweep += 1;
                }
                starts.push(first.started_us);
                let peak_lv = peak_row.level.expect("peak row must have level");
                if overall_peak
                    .as_ref()
                    .is_none_or(|(best, _)| peak_lv > *best)
                {
                    *overall_peak = Some((peak_lv, peak_row.id.clone()));
                }
                let w = widest_row.width.expect("widest row must have width");
                let entry = DossierEpisodeEntry {
                    from: first.started_str.clone(),
                    until: end_row.ended_str.clone(),
                    seconds: (micros as f64) / 1_000_000.0,
                    sweeps: run.len(),
                    first_sweep_id: first.id.clone(),
                    last_sweep_id: last.id.clone(),
                    min_level: min_lv,
                    max_level: peak_lv,
                    peak_sweep_id: peak_row.id.clone(),
                    width: DossierEpisodeWidth {
                        bins: w.bins,
                        min_hz: w.min_hz,
                        max_hz: w.max_hz,
                        sweep_id: widest_row.id.clone(),
                        reaches_edge: w.reaches_edge,
                    },
                };
                let neg_pos = -(position as isize);
                kept.push((micros, neg_pos, entry));
                if kept.len() >= 2 * MAX_KEPT_EPISODES {
                    kept.sort_by_key(|a| std::cmp::Reverse((a.0, a.1)));
                    kept.truncate(MAX_KEPT_EPISODES);
                }
            };

        let mut run: Vec<&DossierRow> = Vec::new();
        let mut run_end_us: i64 = 0;
        for row in &self.rows {
            if row.level.is_none() {
                close_run(
                    &run,
                    &mut episode_count,
                    &mut total_episode_us,
                    &mut single_sweep,
                    &mut all_levels,
                    &mut starts,
                    &mut overall_peak,
                    &mut kept,
                );
                run.clear();
                continue;
            }
            if !run.is_empty() {
                let idle = row.started_us - run_end_us;
                if let Some(lim_half) = limit_half_us
                    && i128::from(idle) * 2 > lim_half
                {
                    close_run(
                        &run,
                        &mut episode_count,
                        &mut total_episode_us,
                        &mut single_sweep,
                        &mut all_levels,
                        &mut starts,
                        &mut overall_peak,
                        &mut kept,
                    );
                    breaks += 1;
                    run.clear();
                }
            }
            if run.is_empty() || row.ended_us >= run_end_us {
                run_end_us = row.ended_us;
            }
            run.push(row);
        }
        close_run(
            &run,
            &mut episode_count,
            &mut total_episode_us,
            &mut single_sweep,
            &mut all_levels,
            &mut starts,
            &mut overall_peak,
            &mut kept,
        );
        kept.sort_by_key(|a| std::cmp::Reverse((a.0, a.1)));
        if kept.len() > MAX_KEPT_EPISODES {
            kept.truncate(MAX_KEPT_EPISODES);
        }

        let total_episode_seconds = (total_episode_us as f64) / 1_000_000.0;
        let share = if duration_seconds != 0.0 {
            total_episode_seconds / duration_seconds
        } else {
            0.0
        };
        let episodes = DossierEpisodes {
            count: episode_count,
            total_seconds: total_episode_seconds,
            single_sweep,
            kept: kept.len(),
            list: kept.into_iter().map(|(_, _, entry)| entry).collect(),
            share,
        };

        let levels = if all_levels.is_empty() {
            None
        } else {
            let mut min_lv = all_levels[0];
            for &lv in &all_levels[1..] {
                if lv < min_lv {
                    min_lv = lv;
                }
            }
            let (max_lv, max_id) =
                overall_peak.expect("non-empty exceeding levels must have overall peak");
            Some(DossierLevels {
                exceeding_sweeps: all_levels.len(),
                min: min_lv,
                median: safe_float_median(&all_levels),
                max: max_lv,
                max_sweep_id: max_id,
            })
        };

        let schedule = build_schedule(&starts);

        let conditions = DossierConditions {
            session_id: session_id.clone(),
            stream_id: stream_id.clone(),
            from: request.from.clone(),
            until: request.until.clone(),
            started_at: first_started_at,
            ended_at: self.max_ended_at,
            duration_seconds,
            before_seconds,
            after_seconds,
            sweeps: self.total_sweeps,
            boundary,
            frequency_hz: self.frequency_hz,
            threshold_dbm: self.threshold_dbm,
            comparison: "strictly_greater".to_owned(),
            median_cycle_seconds,
            break_threshold_seconds,
            threshold_from: threshold_from.to_owned(),
            covering_sweeps: self.covering_sweeps,
            settings_variants: self.settings_variants.len(),
            breaks,
        };

        let not_established = build_dossier_limits(&conditions, levels.is_some());
        let record_sha256 = hex_lower(&self.record_hasher.finalize());
        let source = DossierSource {
            session_id,
            stream_id,
            from: request.from.clone(),
            until: request.until.clone(),
            boundary,
            sweeps: self.total_sweeps,
            frequency_hz: self.frequency_hz,
            record_sha256,
        };
        let dossier = CandidateDossier {
            method: METHOD.to_owned(),
            source: source.clone(),
            conditions,
            levels,
            episodes,
            schedule,
            not_established,
        };
        Ok(CandidateDossierEnvelope {
            source,
            frequency_hz: self.frequency_hz,
            threshold_dbm: self.threshold_dbm,
            max_gap_seconds: request.max_gap_seconds,
            dossier,
        })
    }
}

fn build_schedule(starts: &[i64]) -> Option<DossierSchedule> {
    if starts.len() < 2 {
        return None;
    }
    let mut sorted: Vec<i64> = starts.windows(2).map(|w| w[1] - w[0]).collect();
    sorted.sort_unstable();
    let min_us = *sorted.first()?;
    let max_us = *sorted.last()?;
    let n = sorted.len();
    let (median_seconds, irregular) = if n % 2 == 1 {
        let middle = sorted[n / 2];
        let irr = sorted
            .iter()
            .filter(|&&v| {
                100 * i128::from(v - middle).abs()
                    > i128::from(TOLERANCE_PERCENT) * i128::from(middle)
            })
            .count();
        ((middle as f64) / 1_000_000.0, irr)
    } else {
        let middle = ((sorted[n / 2 - 1] as f64) + (sorted[n / 2] as f64)) / 2.0;
        let irr = sorted
            .iter()
            .filter(|&&v| 100.0 * ((v as f64) - middle).abs() > (TOLERANCE_PERCENT as f64) * middle)
            .count();
        (middle / 1_000_000.0, irr)
    };
    Some(DossierSchedule {
        intervals: n,
        min_seconds: (min_us as f64) / 1_000_000.0,
        median_seconds,
        max_seconds: (max_us as f64) / 1_000_000.0,
        irregular,
        tolerance_percent: TOLERANCE_PERCENT,
    })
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

fn build_dossier_limits(
    conditions: &DossierConditions,
    has_levels: bool,
) -> Vec<DossierDisclaimer> {
    let mut limits = vec![DossierDisclaimer {
        code: "selection".to_owned(),
        text: SELECTION_TEXT.to_owned(),
    }];
    for &(code, text) in &LIMITS {
        limits.push(DossierDisclaimer {
            code: code.to_owned(),
            text: if code == "probability" {
                probability_text("с одним порогом")
            } else {
                text.to_owned()
            },
        });
    }
    if has_levels {
        limits.push(DossierDisclaimer {
            code: "identification".to_owned(),
            text: IDENTIFICATION_TEXT.to_owned(),
        });
        limits.push(DossierDisclaimer {
            code: "duration".to_owned(),
            text: EPISODE_DURATION_TEXT.to_owned(),
        });
        limits.push(DossierDisclaimer {
            code: "width".to_owned(),
            text: WIDTH_TEXT.to_owned(),
        });
    }
    if conditions.breaks > 0
        && let Some(length) = conditions.break_threshold_seconds
    {
        limits.push(DossierDisclaimer {
            code: "breaks".to_owned(),
            text: format!(
                "Разрывы записи длиннее {} с разделяют эпизоды: по обе стороны разрыва могла быть одна передача.",
                decimal_text(length)
            ),
        });
    }
    if conditions.sweeps > 1 {
        limits.push(DossierDisclaimer {
            code: "rule".to_owned(),
            text: if conditions.threshold_from == "option" {
                OPTION_TEXT.to_owned()
            } else {
                RULE_TEXT.to_owned()
            },
        });
    }
    if conditions.before_seconds.is_some_and(|b| b > 0.0)
        || conditions.after_seconds.is_some_and(|a| a > 0.0)
    {
        limits.push(DossierDisclaimer {
            code: "period_edges".to_owned(),
            text: format!(
                "Период задан шире записи: {} свипов потока в архиве нет, наблюдение в это время не оценивалось.",
                edges_text(conditions.before_seconds, conditions.after_seconds)
            ),
        });
    }
    if conditions.settings_variants > 1 {
        limits.push(DossierDisclaimer {
            code: "different_settings".to_owned(),
            text: format!(
                "Настройки свипа в свипах с отсчётом этой частоты различаются ({}): уровни сравнивались с одним порогом при разных условиях измерения.",
                plural(
                    conditions.settings_variants,
                    "различный набор",
                    "различных набора",
                    "различных наборов"
                )
            ),
        });
    }
    limits
}

// --- Character-exact Russian text rendering (`candidate_dossier.render_dossier`) ---

fn period_text(c: &DossierConditions) -> String {
    match (&c.from, &c.until) {
        (Some(s), Some(u)) => format!("Период задан с {s} по {u}."),
        (Some(s), None) => format!("Период задан с {s}, конец не ограничен."),
        (None, Some(u)) => format!("Период задан до {u}, начало не ограничено."),
        (None, None) => {
            "Период не ограничен: входят все свипы потока, записанные в архив.".to_owned()
        }
    }
}

fn conditions_text(c: &DossierConditions) -> String {
    format!(
        "Условия. Сеанс {}, поток {}. {} Свипы записаны с {} по {}, {} с: {}; учтены свипы, поступившие в архив с порядковым номером не больше {}. Кандидат — частота {}; порог {} dBm, регистрируется уровень строго выше него.",
        shown(&c.session_id),
        shown(&c.stream_id),
        period_text(c),
        c.started_at,
        c.ended_at,
        decimal_text(c.duration_seconds),
        plural(c.sweeps, "свип", "свипа", "свипов"),
        c.boundary,
        frequency_text(c.frequency_hz),
        decimal_text(c.threshold_dbm),
    )
}

fn coverage_text(c: &DossierConditions) -> String {
    let rest = c.sweeps - c.covering_sweeps;
    let head = format!(
        "Наблюдение частоты. Отсчёт {} есть в сетке {} из {} периода",
        frequency_text(c.frequency_hz),
        c.covering_sweeps,
        plural(c.sweeps, "свипа", "свипов", "свипов")
    );
    let tail = if rest == 0 {
        String::new()
    } else {
        format!("; в остальных {rest} частота не измерялась: их сетка не содержит этого отсчёта")
    };
    match c.median_cycle_seconds {
        None => format!("{head}{tail}."),
        Some(cycle) => format!(
            "{head}{tail}. Медианный цикл записи {} с.",
            decimal_text(cycle)
        ),
    }
}

fn rule_text(c: &DossierConditions) -> String {
    let Some(length) = c.break_threshold_seconds else {
        return "В периоде один свип: промежутков между свипами нет, разрывы записи не оцениваются.".to_owned();
    };
    if c.sweeps < 2 {
        return "В периоде один свип: промежутков между свипами нет, разрывы записи не оцениваются.".to_owned();
    }
    if c.threshold_from == "option" {
        format!(
            "Разрыв записи — промежуток между свипами длиннее {} с (ключ --max-gap).",
            decimal_text(length)
        )
    } else {
        format!(
            "Разрыв записи — промежуток между свипами длиннее {} с ({BREAK_FACTOR} медианных цикла записи).",
            decimal_text(length)
        )
    }
}

fn registered_text(dossier: &CandidateDossier) -> String {
    let c = &dossier.conditions;
    let Some(ref levels) = dossier.levels else {
        return format!(
            "По порогу. Уровень на частоте строго выше порога не зарегистрирован: все {} не выше порога. Это не означает отсутствия устройств.",
            plural(c.covering_sweeps, "отсчёт", "отсчёта", "отсчётов")
        );
    };
    let ep = &dossier.episodes;
    format!(
        "По порогу. Уровень на частоте строго выше порога в {} из {}: {}, вместе {} с из {} с записи ({}). Уровень в этих свипах: наименьший {} dBm, медианный {} dBm, наибольший {} dBm (свип {}).",
        plural(levels.exceeding_sweeps, "отсчёте", "отсчётах", "отсчётах"),
        plural(c.covering_sweeps, "свипа", "свипов", "свипов"),
        plural(ep.count, "эпизод", "эпизода", "эпизодов"),
        decimal_text(ep.total_seconds),
        decimal_text(c.duration_seconds),
        percent_text(ep.share),
        decimal_text(levels.min),
        decimal_text(levels.median),
        decimal_text(levels.max),
        shown(&levels.max_sweep_id),
    )
}

fn episode_entry_text(entry: &DossierEpisodeEntry) -> String {
    let which = if entry.sweeps > 1 {
        format!(
            "{}, от свипа {} до {}",
            plural(entry.sweeps, "свип", "свипа", "свипов"),
            shown(&entry.first_sweep_id),
            shown(&entry.last_sweep_id),
        )
    } else {
        format!("1 свип {}", shown(&entry.first_sweep_id))
    };
    let level = if entry.min_level == entry.max_level {
        format!("уровень {} dBm", decimal_text(entry.min_level))
    } else {
        format!(
            "уровень от {} до {} dBm, наибольший в свипе {}",
            decimal_text(entry.min_level),
            decimal_text(entry.max_level),
            shown(&entry.peak_sweep_id),
        )
    };
    let w = &entry.width;
    let span = if w.bins == 1 {
        frequency_text(w.min_hz)
    } else {
        format!(
            "от {} до {}",
            frequency_text(w.min_hz),
            frequency_text(w.max_hz)
        )
    };
    let edge_suffix = if w.reaches_edge {
        ", у края сетки"
    } else {
        ""
    };
    let wide = format!(
        "ширина {} подряд ({span}), свип {}{edge_suffix}",
        plural(
            w.bins,
            "частотный отсчёт",
            "частотных отсчёта",
            "частотных отсчётов"
        ),
        shown(&w.sweep_id),
    );
    format!(
        "с {} по {} ({} с): {which}; {level}; {wide}.",
        entry.from,
        entry.until,
        decimal_text(entry.seconds),
    )
}

fn episodes_lines(dossier: &CandidateDossier) -> Vec<String> {
    let ep = &dossier.episodes;
    if ep.count == 0 {
        return vec!["Эпизодов нет: свипов с превышением порога в периоде не записано.".to_owned()];
    }
    let mut head = if ep.count == ep.list.len() {
        format!(
            "Эпизоды ({}), длиннее первыми.",
            plural(ep.count, "эпизод", "эпизода", "эпизодов")
        )
    } else {
        format!(
            "Эпизоды ({}; показаны {} длиннейших, остальные учтены числами).",
            ep.count,
            ep.list.len()
        )
    };
    if ep.single_sweep > 0 {
        head.push(' ');
        head.push_str(&format!(
            "{} — из одного свипа.",
            plural(ep.single_sweep, "эпизод", "эпизода", "эпизодов")
        ));
    }
    let mut out = vec![head];
    for entry in ep.list.iter().take(MAX_SHOWN_EPISODES) {
        out.push(format!("- {}", episode_entry_text(entry)));
    }
    if ep.list.len() > MAX_SHOWN_EPISODES {
        let hidden = ep.list.len() - MAX_SHOWN_EPISODES;
        out.push(format!(
            "Ещё {} не показаны; их данные — в артефакте карточки (--json).",
            plural(hidden, "эпизод", "эпизода", "эпизодов")
        ));
    }
    out
}

fn schedule_text(dossier: &CandidateDossier) -> String {
    let Some(ref sched) = dossier.schedule else {
        return "Повторение. Эпизод один: интервалов между началами эпизодов нет.".to_owned();
    };
    format!(
        "Повторение. Интервалы между началами эпизодов ({}): наименьший {} с, медианный {} с, наибольший {} с; отличаются от медианы больше чем на {} % — {} из {}.",
        plural(sched.intervals, "интервал", "интервала", "интервалов"),
        decimal_text(sched.min_seconds),
        decimal_text(sched.median_seconds),
        decimal_text(sched.max_seconds),
        sched.tolerance_percent,
        sched.irregular,
        sched.intervals,
    )
}

pub fn render_dossier(dossier: &CandidateDossier) -> String {
    let mut lines = vec![
        "Карточка кандидата по архиву сеанса".to_owned(),
        String::new(),
        "Описывает одну частоту сетки за период: в скольких свипах её уровень был выше порога, как эти свипы складываются в эпизоды и как эпизоды повторяются. Это не опознание источника.".to_owned(),
        String::new(),
        conditions_text(&dossier.conditions),
        String::new(),
        coverage_text(&dossier.conditions),
        rule_text(&dossier.conditions),
        String::new(),
        registered_text(dossier),
    ];
    lines.extend(episodes_lines(dossier));
    lines.push(String::new());
    lines.push(schedule_text(dossier));
    lines.push(String::new());
    lines.push("Что этим не доказано.".to_owned());
    for entry in &dossier.not_established {
        lines.push(format!("- {}", entry.text));
    }
    lines.push(String::new());
    lines.join("\n")
}

pub fn export_dossier_text(envelope: &CandidateDossierEnvelope) -> String {
    format!(
        "{}Источник: архив сеанса, {}, SHA-256 записи: {}.\n",
        render_dossier(&envelope.dossier),
        plural(envelope.source.sweeps, "свип", "свипа", "свипов"),
        envelope.source.record_sha256,
    )
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::journal::{parse_python_utc, sweep_row_digest};
    use serde_json::json;

    const EXPECTED_EXAMPLE: &str = "Карточка кандидата по архиву сеанса\n\
\n\
Описывает одну частоту сетки за период: в скольких свипах её уровень был выше порога, как эти свипы складываются в эпизоды и как эпизоды повторяются. Это не опознание источника.\n\
\n\
Условия. Сеанс \"session\", поток \"stream\". Период не ограничен: входят все свипы потока, записанные в архив. Свипы записаны с 2026-12-07T08:00:00Z по 2026-12-07T08:00:49.200000Z, 49.2 с: 40 свипов; учтены свипы, поступившие в архив с порядковым номером не больше 40. Кандидат — частота 100 МГц; порог -60 dBm, регистрируется уровень строго выше него.\n\
\n\
Наблюдение частоты. Отсчёт 100 МГц есть в сетке 40 из 40 свипов периода. Медианный цикл записи 1 с.\n\
Разрыв записи — промежуток между свипами длиннее 3 с (3 медианных цикла записи).\n\
\n\
По порогу. Уровень на частоте строго выше порога в 9 отсчётах из 40 свипов: 4 эпизода, вместе 5.8 с из 49.2 с записи (11.79 %). Уровень в этих свипах: наименьший -58 dBm, медианный -49 dBm, наибольший -40 dBm (свип \"sweep-005\").\n\
Эпизоды (4 эпизода), длиннее первыми. 2 эпизода — из одного свипа.\n\
- с 2026-12-07T08:00:03Z по 2026-12-07T08:00:07.200000Z (4.2 с): 5 свипов, от свипа \"sweep-003\" до \"sweep-007\"; уровень от -52 до -40 dBm, наибольший в свипе \"sweep-005\"; ширина 3 частотных отсчёта подряд (от 99.99 МГц до 100.01 МГц), свип \"sweep-005\".\n\
- с 2026-12-07T08:00:40Z по 2026-12-07T08:00:41.200000Z (1.2 с): 2 свипа, от свипа \"sweep-030\" до \"sweep-031\"; уровень от -49 до -44 dBm, наибольший в свипе \"sweep-030\"; ширина 2 частотных отсчёта подряд (от 100 МГц до 100.01 МГц), свип \"sweep-030\".\n\
- с 2026-12-07T08:00:15Z по 2026-12-07T08:00:15.200000Z (0.2 с): 1 свип \"sweep-015\"; уровень -55 dBm; ширина 1 частотный отсчёт подряд (100 МГц), свип \"sweep-015\".\n\
- с 2026-12-07T08:00:29Z по 2026-12-07T08:00:29.200000Z (0.2 с): 1 свип \"sweep-029\"; уровень -58 dBm; ширина 1 частотный отсчёт подряд (100 МГц), свип \"sweep-029\".\n\
\n\
Повторение. Интервалы между началами эпизодов (3 интервала): наименьший 11 с, медианный 12 с, наибольший 14 с; отличаются от медианы больше чем на 10 % — 1 из 3.\n\
\n\
Что этим не доказано.\n\
- Заключение относится к свипам, записанным в архив к моменту чтения: свипы периода, поступившие позднее, в него не входили.\n\
- «Не обнаружено» не означает «отсутствует»: молчащий или редко передающий передатчик, проводной, оптический или инфракрасный канал и экранированная техника могли не дать измеримого события.\n\
- Вероятность обнаружения не оценивалась: расчёт сравнивает записанные уровни с одним порогом и не моделирует приёмник, отношение сигнал/шум и детектор.\n\
- Активный передатчик мог остаться незамеченным из-за антенны, поляризации, удалённости, недостаточного динамического диапазона или сильного соседнего сигнала.\n\
- Оценки даны для одной частоты сетки: время на частоте, скачки частоты и сигналы шире шага сетки не моделировались.\n\
- Превышение порога — не опознание источника: зарегистрированный сигнал может быть и легальным, и сторонним; отождествление здесь не выполняется.\n\
- Длительность эпизода — от начала первого свипа с превышением до конца последнего: передача могла быть короче. Передачи короче промежутка между отсчётами этой частоты могли пройти незамеченными, их число не оценивается.\n\
- Ширина посчитана по отсчётам сетки строго выше того же порога рядом с частотой: уже шага сетки не различается, слабые края и излучение за краями сетки не видны.\n\
- Разрывы записи длиннее 3 с разделяют эпизоды: по обе стороны разрыва могла быть одна передача.\n\
- Порог разрыва посчитан по медианному циклу записи, а не по модели прибора: пропуски не длиннее порога разрывом не считаются.\n\
Источник: архив сеанса, 40 свипов, SHA-256 записи: c299772157cc9b85f651680269d24f329c478351e3c5696bddeeaaf8cfa51918.\n";

    #[test]
    fn renders_documented_forty_sweep_example_and_sha256_bit_for_bit() {
        let grid = [
            99_980_000_i64,
            99_990_000,
            100_000_000,
            100_010_000,
            100_020_000,
        ];
        let freq_json = "[99980000,99990000,100000000,100010000,100020000]";

        let req = validate_dossier_request(&json!({
            "frequency_hz": 100_000_000_i64,
            "threshold_dbm": -60,
        }))
        .unwrap();

        let mut builder = DossierBuilder::new(req.frequency_hz, req.threshold_dbm);
        for number in 0..40usize {
            let start_sec = if number < 30 { number } else { number + 10 };
            let started_raw = format!("2026-12-07T08:00:{start_sec:02}.000000Z");
            let ended_raw = format!("2026-12-07T08:00:{start_sec:02}.200000Z");
            let settings_json = r#"{"adapter":"simulator","rbw_hz":10000}"#.to_owned();
            let settings: Value = serde_json::from_str(&settings_json).unwrap();
            let (s_us, s_str) = parse_python_utc(&started_raw, "started_at").unwrap();
            let (e_us, e_str) = parse_python_utc(&ended_raw, "ended_at").unwrap();
            let levels: [f64; 5] = match number {
                3 => [-90.0, -90.0, -50.0, -90.0, -90.0],
                4 => [-90.0, -90.0, -45.0, -58.0, -90.0],
                5 => [-90.0, -55.0, -40.0, -52.0, -90.0],
                6 => [-90.0, -90.0, -47.0, -90.0, -90.0],
                7 => [-90.0, -90.0, -52.0, -90.0, -90.0],
                15 => [-90.0, -90.0, -55.0, -90.0, -90.0],
                29 => [-90.0, -90.0, -58.0, -90.0, -90.0],
                30 => [-90.0, -90.0, -44.0, -57.0, -90.0],
                31 => [-90.0, -90.0, -49.0, -90.0, -90.0],
                _ => [-90.0; 5],
            };
            let levels_json = format!(
                "[{:.1},{:.1},{:.1},{:.1},{:.1}]",
                levels[0], levels[1], levels[2], levels[3], levels[4]
            );
            let id = format!("sweep-{number:03}");
            let digest = sweep_row_digest(&[
                &id,
                "session",
                "stream",
                &started_raw,
                &ended_raw,
                freq_json,
                &levels_json,
                "dBm",
                &settings_json,
            ]);
            builder
                .add(&PeriodSweepInput {
                    id: &id,
                    session_id: "session",
                    stream_id: "stream",
                    started_us: s_us,
                    started_at: &s_str,
                    ended_us: e_us,
                    ended_at: &e_str,
                    frequencies_hz: &grid,
                    levels: &levels,
                    settings: &settings,
                    sha256: digest,
                })
                .unwrap();
        }

        let envelope = builder.finish(&req, 40).unwrap();
        assert_eq!(
            envelope.source.record_sha256,
            "c299772157cc9b85f651680269d24f329c478351e3c5696bddeeaaf8cfa51918"
        );
        assert_eq!(export_dossier_text(&envelope), EXPECTED_EXAMPLE);
    }

    #[test]
    fn validates_dossier_requests_and_rejects_uncovered_frequency() {
        for bad in [
            json!(null),
            json!({}),
            json!({"frequency_hz": true, "threshold_dbm": -80}),
            json!({"frequency_hz": 100.0, "threshold_dbm": -80}),
            json!({"frequency_hz": -1, "threshold_dbm": -80}),
            json!({"frequency_hz": 9_007_199_254_740_992_i64, "threshold_dbm": -80}),
            json!({"frequency_hz": 100, "threshold_dbm": null}),
            json!({"frequency_hz": 100, "threshold_dbm": true}),
            json!({"frequency_hz": 100, "threshold_dbm": -80, "max_gap_seconds": 0}),
            json!({"frequency_hz": 100, "threshold_dbm": -80, "extra": 1}),
        ] {
            assert!(validate_dossier_request(&bad).is_err(), "{bad}");
        }

        let req = validate_dossier_request(&json!({
            "frequency_hz": 150,
            "threshold_dbm": -80,
            "max_gap_seconds": 2.5,
        }))
        .unwrap();
        let mut builder = DossierBuilder::new(req.frequency_hz, req.threshold_dbm);
        builder
            .add(&PeriodSweepInput {
                id: "s1",
                session_id: "sess",
                stream_id: "strm",
                started_us: 1_000_000,
                started_at: "2026-12-07T08:00:01Z",
                ended_us: 1_500_000,
                ended_at: "2026-12-07T08:00:01.500000Z",
                frequencies_hz: &[100, 200],
                levels: &[-70.0, -70.0],
                settings: &json!({"rbw_hz": 10000}),
                sha256: [0u8; 32],
            })
            .unwrap();
        let err = builder.finish(&req, 1).unwrap_err();
        assert!(err.contains("150 Гц не является отсчётом сетки"), "{err}");
    }
}
