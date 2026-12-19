//! Pure Rust bit-exact port of `radioinspector.observation_conclusion` (`window_observation_conclusion`).
//!
//! Summarizes observation conditions, peak level, optional strictly-greater threshold
//! exceedances, timing-only intercept bounds, and explicit non-establishment disclaimers
//! (`«не обнаружено» ≠ «отсутствует»`, `detection_probability: None`).

use crate::intercept::{InterceptBoundsSummary, summarize_intercept_micros};
use ori_contracts::UtcTimestamp;
use serde::{Deserialize, Serialize};
use serde_json::Value;

pub const METHOD: &str = "window_observation_conclusion";
pub const MAX_TOP_BINS: usize = 5;

pub const LIMITS: [(&str, &str); 4] = [
    (
        "absence",
        "«Не обнаружено» не означает «отсутствует»: молчащий или редко передающий передатчик, проводной, оптический или инфракрасный канал и экранированная техника могли не дать измеримого события.",
    ),
    (
        "probability",
        "Вероятность обнаружения не оценивалась: расчёт использует только интервалы свипов, без уровня сигнала, отношения сигнал/шум и детектора.",
    ),
    (
        "missed_transmitter",
        "Активный передатчик мог остаться незамеченным из-за антенны, поляризации, удалённости, недостаточного динамического диапазона или сильного соседнего сигнала.",
    ),
    (
        "one_frequency",
        "Оценки даны для одной частоты сетки: время на частоте, скачки частоты и сигналы шире шага сетки не моделировались.",
    ),
];

pub const IDENTIFICATION_TEXT: &str = "Превышение порога — не опознание источника: зарегистрированный сигнал может быть и легальным, и сторонним; отождествление здесь не выполняется.";

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub struct ContextCounts {
    pub before: usize,
    pub after: usize,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct WindowSweepItem {
    pub id: String,
    pub started_at: String,
    pub ended_at: String,
    pub levels: Vec<f64>,
    pub settings: Value,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct WindowObservationInput {
    pub session_id: String,
    pub stream_id: String,
    pub anchor_id: String,
    pub level_unit: String,
    pub frequencies_hz: Vec<i64>,
    pub requested: ContextCounts,
    pub missing: ContextCounts,
    pub complete: bool,
    pub items: Vec<WindowSweepItem>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct TopBinExceedance {
    pub offset: usize,
    pub frequency_hz: i64,
    pub exceeding: usize,
    pub samples: usize,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct RegisteredSummary {
    pub threshold_dbm: f64,
    pub comparison: String,
    pub exceeding_samples: usize,
    pub sample_count: usize,
    pub bins_with_exceedance: usize,
    pub bins: usize,
    pub exceedance_counts: Vec<usize>,
    pub top_bins: Vec<TopBinExceedance>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct TimingBoundRow {
    pub seconds: f64,
    pub at_least: Option<f64>,
    pub sequential: Option<f64>,
    pub at_most: Option<f64>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct TimingBlock {
    pub cycle_count: usize,
    pub bounds: Vec<TimingBoundRow>,
    pub shortest_covering_seconds: Option<f64>,
    pub blind_median_seconds: Option<f64>,
    pub blind_max_seconds: Option<f64>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct WindowPeak {
    pub level: f64,
    pub frequency_hz: i64,
    pub offset: usize,
    pub sweep_id: String,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct WindowConditions {
    pub started_at: String,
    pub ended_at: String,
    pub duration_seconds: f64,
    pub min_hz: i64,
    pub max_hz: i64,
    pub points: usize,
    pub level_unit: String,
    pub sweeps: usize,
    pub anchor_id: String,
    pub stream_id: String,
    pub session_id: String,
    pub requested: ContextCounts,
    pub missing: ContextCounts,
    pub complete: bool,
    pub settings: Value,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct DisclaimerEntry {
    pub code: &'static str,
    pub text: String,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct ObservationConclusion {
    pub method: &'static str,
    pub conditions: WindowConditions,
    pub peak: WindowPeak,
    pub registered: Option<RegisteredSummary>,
    pub timing: TimingBlock,
    pub detection_probability: Option<f64>,
    pub not_established: Vec<DisclaimerEntry>,
}

fn lacking_plural(count: usize) -> String {
    let is_one = count % 10 == 1 && count % 100 != 11;
    let noun = if is_one { "свипа" } else { "свипов" };
    format!("{count} {noun}")
}

pub fn timing_block(summary: &InterceptBoundsSummary) -> TimingBlock {
    TimingBlock {
        cycle_count: summary.cycle_count,
        bounds: summary
            .intercept
            .iter()
            .map(|row| TimingBoundRow {
                seconds: row.seconds,
                at_least: row.lower,
                sequential: row.sequential,
                at_most: row.upper,
            })
            .collect(),
        shortest_covering_seconds: summary.guaranteed_seconds.lower,
        blind_median_seconds: summary.blind_seconds.median,
        blind_max_seconds: summary.blind_seconds.max,
    }
}

pub fn registered_summary(
    threshold_dbm: f64,
    counts: Vec<usize>,
    grid: &[i64],
    samples: usize,
) -> RegisteredSummary {
    let mut ranked: Vec<usize> = counts
        .iter()
        .enumerate()
        .filter_map(|(idx, &count)| (count > 0).then_some(idx))
        .collect();
    ranked.sort_by(|&a, &b| counts[b].cmp(&counts[a]).then_with(|| a.cmp(&b)));
    let exceeding_samples = counts.iter().sum();
    let bins_with_exceedance = ranked.len();
    let bins = counts.len();
    let top_bins = ranked
        .into_iter()
        .take(MAX_TOP_BINS)
        .map(|offset| TopBinExceedance {
            offset,
            frequency_hz: grid[offset],
            exceeding: counts[offset],
            samples,
        })
        .collect();
    RegisteredSummary {
        threshold_dbm,
        comparison: "strictly_greater".to_owned(),
        exceeding_samples,
        sample_count: samples,
        bins_with_exceedance,
        bins,
        exceedance_counts: counts,
        top_bins,
    }
}

pub fn build_conclusion(
    window: &WindowObservationInput,
    durations_seconds: &[f64],
    threshold_dbm: Option<f64>,
) -> Result<ObservationConclusion, &'static str> {
    if window.items.is_empty() || window.frequencies_hz.is_empty() {
        return Err("Окно наблюдения пустое: заключение не строится");
    }
    let expected_complete = window.missing.before == 0 && window.missing.after == 0;
    if window.complete != expected_complete {
        return Err("Окно наблюдения несогласовано: число свипов не соответствует запросу");
    }
    if let Some(thr) = threshold_dbm
        && !thr.is_finite()
    {
        return Err("Порог должен быть конечным числом dBm");
    }
    let points = window.frequencies_hz.len();
    let mut starts = Vec::with_capacity(window.items.len());
    let mut ends = Vec::with_capacity(window.items.len());
    for item in &window.items {
        if item.levels.len() != points || item.levels.iter().any(|v| !v.is_finite()) {
            return Err("Некорректные уровни свипа в окне наблюдения");
        }
        let s = item
            .started_at
            .parse::<UtcTimestamp>()
            .map_err(|_| "Некорректная метка времени начала свипа")?
            .unix_micros();
        let e = item
            .ended_at
            .parse::<UtcTimestamp>()
            .map_err(|_| "Некорректная метка времени окончания свипа")?
            .unix_micros();
        if e < s {
            return Err("Окончание свипа раньше начала");
        }
        starts.push(s);
        ends.push(e);
    }
    let summary = summarize_intercept_micros(&starts, &ends, durations_seconds)?;

    let (first_idx, &min_start) = starts
        .iter()
        .enumerate()
        .min_by_key(|&(_, &s)| s)
        .ok_or("Окно наблюдения пустое: заключение не строится")?;
    let mut last_idx = 0usize;
    let mut max_end = ends[0];
    for (idx, &e) in ends.iter().enumerate().skip(1) {
        if e > max_end {
            max_end = e;
            last_idx = idx;
        }
    }
    let span_us = max_end - min_start;
    let duration_seconds = (span_us as f64) / 1_000_000.0;

    let anchor_settings = window
        .items
        .iter()
        .find(|item| item.id == window.anchor_id)
        .ok_or("Опорный свип отсутствует в окне наблюдения")?
        .settings
        .clone();

    let mut best_level = f64::NEG_INFINITY;
    let mut best_offset = 0usize;
    let mut best_sweep_id = String::new();
    let mut has_best = false;
    for item in &window.items {
        for (offset, &level) in item.levels.iter().enumerate() {
            if !has_best || level > best_level {
                has_best = true;
                best_level = level;
                best_offset = offset;
                best_sweep_id.clone_from(&item.id);
            }
        }
    }

    // Python keeps the threshold bits as supplied: `registered.threshold_dbm` stays
    // `-0.0` when requested, and every IEEE-754 comparison above is value-equal for
    // `-0.0` and `0.0`. Normalizing here would break the bit-exact oracle contract.
    let registered = threshold_dbm.map(|thr| {
        let mut counts = vec![0usize; points];
        for item in &window.items {
            for (i, &lvl) in item.levels.iter().enumerate() {
                if lvl > thr {
                    counts[i] += 1;
                }
            }
        }
        registered_summary(thr, counts, &window.frequencies_hz, window.items.len())
    });

    let mut limits: Vec<DisclaimerEntry> = LIMITS
        .iter()
        .map(|&(code, text)| DisclaimerEntry {
            code,
            text: text.to_owned(),
        })
        .collect();
    if registered
        .as_ref()
        .is_some_and(|reg| reg.exceeding_samples > 0)
    {
        limits.push(DisclaimerEntry {
            code: "identification",
            text: IDENTIFICATION_TEXT.to_owned(),
        });
    }
    if !window.complete {
        limits.push(DisclaimerEntry {
            code: "incomplete_window",
            text: format!(
                "Окно неполное: не хватает {} до и {} после опорного; наблюдение вне попавших в окно свипов не оценивалось.",
                lacking_plural(window.missing.before),
                lacking_plural(window.missing.after),
            ),
        });
    }

    Ok(ObservationConclusion {
        method: METHOD,
        conditions: WindowConditions {
            started_at: window.items[first_idx].started_at.clone(),
            ended_at: window.items[last_idx].ended_at.clone(),
            duration_seconds,
            min_hz: window.frequencies_hz[0],
            max_hz: *window
                .frequencies_hz
                .last()
                .expect("validated non-empty frequency grid"),
            points,
            level_unit: window.level_unit.clone(),
            sweeps: window.items.len(),
            anchor_id: window.anchor_id.clone(),
            stream_id: window.stream_id.clone(),
            session_id: window.session_id.clone(),
            requested: window.requested,
            missing: window.missing,
            complete: window.complete,
            settings: anchor_settings,
        },
        peak: WindowPeak {
            level: best_level,
            frequency_hz: window.frequencies_hz[best_offset],
            offset: best_offset,
            sweep_id: best_sweep_id,
        },
        registered,
        timing: timing_block(&summary),
        detection_probability: None,
        not_established: limits,
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn model_window() -> WindowObservationInput {
        let intervals = [
            ("2026-11-08T00:00:00Z", "2026-11-08T00:00:00.500000Z"),
            ("2026-11-08T00:00:02Z", "2026-11-08T00:00:02.250000Z"),
            ("2026-11-08T00:00:03Z", "2026-11-08T00:00:04Z"),
            ("2026-11-08T00:00:06Z", "2026-11-08T00:00:06.500000Z"),
        ];
        let levels = [
            vec![-85.5, -72.25, -90.0],
            vec![-84.0, -73.5, -91.25],
            vec![-86.25, -71.0, -89.5],
            vec![-85.0, -72.5, -90.75],
        ];
        let items = intervals
            .into_iter()
            .zip(levels)
            .enumerate()
            .map(|(i, ((s, e), lvls))| WindowSweepItem {
                id: format!("sweep-{}", i + 1),
                started_at: s.to_owned(),
                ended_at: e.to_owned(),
                levels: lvls,
                settings: json!({"rbw_hz": 10000, "sequence": i + 1}),
            })
            .collect();
        WindowObservationInput {
            session_id: "session".to_owned(),
            stream_id: "s".to_owned(),
            anchor_id: "sweep-3".to_owned(),
            level_unit: "dBm".to_owned(),
            frequencies_hz: vec![100_000_000, 100_100_000, 100_200_000],
            requested: ContextCounts {
                before: 2,
                after: 1,
            },
            missing: ContextCounts {
                before: 0,
                after: 0,
            },
            complete: true,
            items,
        }
    }

    #[test]
    fn golden_window_matches_python_oracle_with_and_without_threshold() {
        let win = model_window();
        let durations = [0.125, 1.0, 2.5, 5.0];
        let concl = build_conclusion(&win, &durations, Some(-75.0)).unwrap();
        assert_eq!(concl.method, "window_observation_conclusion");
        assert_eq!(concl.detection_probability, None);
        assert_eq!(concl.conditions.duration_seconds, 6.5);
        assert_eq!(concl.peak.level, -71.0);
        assert_eq!(concl.peak.frequency_hz, 100_100_000);
        assert_eq!(concl.peak.sweep_id, "sweep-3");
        let reg = concl.registered.as_ref().unwrap();
        assert_eq!(reg.exceeding_samples, 4);
        assert_eq!(reg.bins_with_exceedance, 1);
        assert_eq!(reg.exceedance_counts, vec![0, 4, 0]);
        assert_eq!(reg.top_bins[0].frequency_hz, 100_100_000);
        assert_eq!(concl.timing.shortest_covering_seconds, Some(3.5));
        assert_eq!(concl.timing.blind_median_seconds, Some(1.5));
        assert_eq!(concl.timing.blind_max_seconds, Some(2.0));
        assert_eq!(concl.not_established.len(), 5);
        assert_eq!(concl.not_established[4].code, "identification");

        let no_thr = build_conclusion(&win, &durations, None).unwrap();
        assert!(no_thr.registered.is_none());
        assert_eq!(no_thr.not_established.len(), 4);
    }

    #[test]
    fn incomplete_window_and_disagreeing_completeness_are_enforced() {
        let mut win = model_window();
        win.requested = ContextCounts {
            before: 3,
            after: 3,
        };
        win.missing = ContextCounts {
            before: 1,
            after: 2,
        };
        assert!(build_conclusion(&win, &[1.0], None).is_err());
        win.complete = false;
        let concl = build_conclusion(&win, &[1.0], Some(-60.0)).unwrap();
        assert_eq!(concl.registered.as_ref().unwrap().exceeding_samples, 0);
        let inc = concl.not_established.last().unwrap();
        assert_eq!(inc.code, "incomplete_window");
        assert!(inc.text.contains("не хватает 1 свипа до и 2 свипов после"));
    }
}
