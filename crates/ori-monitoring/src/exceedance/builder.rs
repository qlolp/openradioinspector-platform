//! Accumulates exceedances over the sweeps of one period.

use super::MAX_KEPT_REGIONS;
use super::kernel::{KernelSweep, exact6};
use crate::journal::{hex_lower, period_bounds, shown};
use crate::period::{PeriodConditions, PeriodSweepInput};
use serde::Serialize;
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::cmp::Ordering;
use std::collections::{BinaryHeap, HashSet};

type PeriodFinish = (
    PeriodConditions,
    Vec<Value>,
    Value,
    Value,
    Option<Value>,
    String,
);

const ORDER: &str = "Свипы периода должны идти в порядке времени начала";
const OWNER: &str = "Свипы периода принадлежат разным сеансам или потокам";
const BOUNDARY: &str = "Граница поступления должна быть целым неотрицательным числом";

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

pub(super) struct Builder {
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

fn unfit(template: &str, sweep: &str, reason: &str) -> String {
    template
        .replace("{sweep}", &shown(sweep))
        .replace("{reason}", reason)
}

impl ActiveRun {
    pub(super) fn new(item: &PeriodSweepInput<'_>) -> Self {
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

    pub(super) fn add(&mut self, item: &PeriodSweepInput<'_>, kernel: &KernelSweep) {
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
    pub(super) fn new() -> Self {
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

    pub(super) fn add(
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

    pub(super) fn finish(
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
