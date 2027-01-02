//! Accumulates exceedances over the sweeps of one period.

use super::MAX_KEPT_REGIONS;
use super::kernel::{KernelSweep, Region, exact6, may_exceed};
use crate::journal::{hex_lower, period_bounds, shown};
use crate::period::{PeriodConditions, PeriodSweepInput};
use serde::Serialize;
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::cmp::Ordering;
use std::collections::{BinaryHeap, HashSet};

pub(super) struct PeriodFinish {
    pub(super) conditions: PeriodConditions,
    pub(super) runs: Vec<Value>,
    pub(super) registered: Value,
    pub(super) regions: Value,
    pub(super) peak: Option<Value>,
    pub(super) record: String,
}

#[derive(Default)]
struct Registered {
    exceeding: usize,
    samples: usize,
    bins: usize,
}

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

/// Smallest number of sources at which unreferenced ones are reclaimed.
const MIN_SOURCE_LIMIT: usize = 256;

/// Identity of a sweep that produced at least one exceedance in a run.
struct Source {
    id: String,
    started_at: String,
}

/// Exceedances of one bin. `peak`, `first` and `last` index `ActiveRun::sources`.
#[derive(Clone, Copy, Default)]
struct BinStats {
    count: usize,
    excess: f64,
    peak: usize,
    first: usize,
    last: usize,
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
    sources: Vec<Source>,
    source_limit: usize,
    bins: Vec<BinStats>,
    exceeding: usize,
    regions: usize,
}

pub(super) struct Builder {
    first: Option<SweepMeta>,
    max_ended_us: i64,
    max_ended_at: String,
    total: usize,
    record: Sha256,
    runs: Vec<Value>,
    registered: Registered,
    run: Option<ActiveRun>,
    kept: BinaryHeap<RankedRegion>,
    count: usize,
    points: usize,
    peak: Option<KeptRegion>,
    order: Option<(i64, String)>,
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
            sources: Vec::new(),
            source_limit: MIN_SOURCE_LIMIT,
            bins: vec![BinStats::default(); points],
            exceeding: 0,
            regions: 0,
        }
    }

    pub(super) fn add(&mut self, item: &PeriodSweepInput<'_>, kernel: &KernelSweep) {
        self.low = Some(self.low.map_or(kernel.low, |low| low.min(kernel.low)));
        self.high = Some(self.high.map_or(kernel.high, |high| high.max(kernel.high)));
        if !kernel.regions.is_empty() {
            let source = self.sources.len();
            self.sources.push(Source {
                id: item.id.to_owned(),
                started_at: item.started_at.to_owned(),
            });
            for region in &kernel.regions {
                let span = region.start_index..=region.end_index;
                for (bin, &excess) in self.bins[span.clone()].iter_mut().zip(&kernel.excess[span]) {
                    if bin.count == 0 {
                        bin.excess = exact6(excess);
                        bin.peak = source;
                        bin.first = source;
                    } else if may_exceed(excess, bin.excess) {
                        let rounded = exact6(excess);
                        if rounded > bin.excess {
                            bin.excess = rounded;
                            bin.peak = source;
                        }
                    }
                    bin.count += 1;
                    bin.last = source;
                }
            }
            if self.sources.len() >= self.source_limit {
                self.reclaim_sources();
            }
        }
        self.exceeding += kernel
            .regions
            .iter()
            .map(|region| region.points)
            .sum::<usize>();
        self.regions += kernel.regions.len();
        if !self.settings.contains(&kernel.settings_key) {
            self.settings.insert(kernel.settings_key.clone());
        }
        self.sweeps += 1;
        if self.sweeps == 1 || item.ended_us >= self.ended_us {
            self.ended_us = item.ended_us;
            item.ended_at.clone_into(&mut self.ended_at);
        }
        item.id.clone_into(&mut self.last_id);
    }

    /// Drops sources no bin refers to. Each bin holds at most three, and the
    /// next reclamation waits until the survivors have doubled, so memory
    /// follows the grid size and the cost per sweep stays amortized constant.
    fn reclaim_sources(&mut self) {
        const UNUSED: usize = usize::MAX;
        let mut moved = vec![UNUSED; self.sources.len()];
        for bin in self.bins.iter().filter(|bin| bin.count > 0) {
            for source in [bin.peak, bin.first, bin.last] {
                moved[source] = 0;
            }
        }
        let (mut index, mut kept) = (0, 0);
        self.sources.retain(|_| {
            let slot = &mut moved[index];
            index += 1;
            if *slot == UNUSED {
                return false;
            }
            *slot = kept;
            kept += 1;
            true
        });
        for bin in self.bins.iter_mut().filter(|bin| bin.count > 0) {
            bin.peak = moved[bin.peak];
            bin.first = moved[bin.first];
            bin.last = moved[bin.last];
        }
        self.source_limit = (2 * kept).max(MIN_SOURCE_LIMIT);
    }

    fn result(self, total: &mut Registered) -> Value {
        let mut ranked: Vec<usize> = (0..self.grid.len())
            .filter(|offset| self.bins[*offset].count > 0)
            .collect();
        ranked.sort_unstable_by(|left, right| {
            self.bins[*right]
                .count
                .cmp(&self.bins[*left].count)
                .then(left.cmp(right))
        });
        let bins: Vec<Value> = ranked
            .iter()
            .map(|&offset| {
                let bin = self.bins[offset];
                json!({
                    "offset": offset,
                    "frequency_hz": self.grid[offset],
                    "exceeding": bin.count,
                    "samples": self.sweeps,
                    "max_excess_db": bin.excess,
                    "sweep_id": self.sources[bin.peak].id,
                    "first_at": self.sources[bin.first].started_at,
                    "last_at": self.sources[bin.last].started_at,
                })
            })
            .collect();
        let samples = self.sweeps * self.grid.len();
        total.exceeding += self.exceeding;
        total.samples += samples;
        total.bins += ranked.len();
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
                "samples": samples,
                "bins_with_exceedance": ranked.len(),
                "regions": self.regions,
            },
            "bins": bins,
        })
    }
}

impl KeptRegion {
    fn new(
        item: &PeriodSweepInput<'_>,
        region: &Region,
        peak_excess_db: f64,
        run: usize,
        ordinal: usize,
    ) -> Self {
        Self {
            sweep_id: item.id.to_owned(),
            started_at: item.started_at.to_owned(),
            from_hz: region.start_frequency_hz,
            to_hz: region.end_frequency_hz,
            offset_from: region.start_index,
            offset_to: region.end_index,
            points: region.points,
            peak_hz: region.peak_frequency_hz,
            peak_excess_db,
            run,
            ordinal,
        }
    }
}

impl Builder {
    pub(super) fn new() -> Self {
        Self {
            first: None,
            max_ended_us: 0,
            max_ended_at: String::new(),
            total: 0,
            record: Sha256::new(),
            runs: Vec::new(),
            registered: Registered::default(),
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
            self.runs.push(run.result(&mut self.registered));
        }
    }

    fn keep(&mut self, item: &PeriodSweepInput<'_>, kernel: &KernelSweep, run: usize) {
        for region in &kernel.regions {
            self.count += 1;
            self.points += region.points;
            let ordinal = self.count;
            let entry =
                |peak_excess_db| KeptRegion::new(item, region, peak_excess_db, run, ordinal);
            // A later region of the same width always loses to the kept one.
            let admitted = self.kept.len() < MAX_KEPT_REGIONS
                || self
                    .kept
                    .peek()
                    .is_some_and(|weakest| region.points > weakest.0.points);
            let may_peak = self
                .peak
                .as_ref()
                .is_none_or(|peak| may_exceed(region.peak_excess_db, peak.peak_excess_db));
            if !admitted && !may_peak {
                continue;
            }
            let rounded = exact6(region.peak_excess_db);
            if self
                .peak
                .as_ref()
                .is_none_or(|peak| rounded > peak.peak_excess_db)
            {
                self.peak = Some(entry(rounded));
            }
            if admitted {
                if self.kept.len() == MAX_KEPT_REGIONS {
                    self.kept.pop();
                }
                self.kept.push(RankedRegion(entry(rounded)));
            }
        }
    }

    pub(super) fn add(
        &mut self,
        item: &PeriodSweepInput<'_>,
        kernel: Result<&KernelSweep, String>,
        unfit_template: &str,
    ) -> Result<(), String> {
        if let Some((started_us, id)) = &self.order
            && (item.started_us, item.id) <= (*started_us, id.as_str())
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
        if self
            .run
            .as_ref()
            .is_some_and(|run| run.grid.as_slice() != item.frequencies_hz)
        {
            self.close();
        }
        let run_number = self.runs.len() + 1;
        let run = self.run.get_or_insert_with(|| ActiveRun::new(item));
        let kernel = kernel.map_err(|reason| unfit(unfit_template, item.id, &reason))?;
        run.add(item, kernel);
        if !kernel.regions.is_empty() {
            self.keep(item, kernel, run_number);
        }
        let (started_us, id) = self.order.get_or_insert_default();
        *started_us = item.started_us;
        item.id.clone_into(id);
        self.record.update(item.sha256);
        self.total += 1;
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
        let registered = json!({
            "exceeding_samples": self.registered.exceeding,
            "samples": self.registered.samples,
            "bins_with_exceedance": self.registered.bins,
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
            .map(serde_json::to_value)
            .transpose()
            .map_err(|error| error.to_string())?;
        Ok(PeriodFinish {
            conditions,
            runs: self.runs,
            registered,
            regions,
            peak,
            record: hex_lower(&self.record.finalize()),
        })
    }
}
