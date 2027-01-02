//! A small, frozen reference per Field receive window. The host supplies one
//! complete, ordered sweep at a time; silence or a failed read is never a sweep.
//! Unlike the full robust-city-v1 detector, this short reference is not a
//! qualified desktop baseline and is never stored under that detector version.

use crate::stats::Middle;
use crate::{Parameters, canonical::write_canonical_to_sha256, stable};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::ops::Range;

const VERSION: u8 = 1;
const MAX_BYTES: usize = 512 * 1024;

#[derive(Deserialize)]
struct Frame {
    frequencies_hz: Vec<u64>,
    levels: Vec<f64>,
    level_unit: String,
    settings: Value,
}

fn valid_levels(values: &[f64], size: usize) -> bool {
    values.len() == size && values.iter().all(|v| (-400.0..=200.0).contains(v))
}

impl Frame {
    fn signature(&self, learn: u32, margin_db: f64) -> Result<String, String> {
        let s = &self.settings;
        let hz = &self.frequencies_hz;
        if self.level_unit != "dBm"
            || !(2..=290).contains(&hz.len())
            || hz[0] == 0
            || hz[hz.len() - 1] > 6_000_000_000
            || hz.windows(2).any(|pair| pair[1] <= pair[0])
            || !valid_levels(&self.levels, hz.len())
            || s["incomplete"] == true
            || s["overload"] == true
            || s.get("artifact_kind").is_some_and(|k| k != "raw_spectrum")
            || s["receive_profile"]
                .as_str()
                .is_none_or(|v| v.trim().is_empty())
            || s["device_identity"]["deviceid"]
                .as_str()
                .is_none_or(|v| v.trim().is_empty())
            || s["rbw_requested_hz"].as_u64().is_none_or(|rbw| rbw == 0)
        {
            return Err(
                "Нужен полный исходный спектр в дБм с проверенной сеткой и прибором".into(),
            );
        }
        // Sequence, pass number, timestamps and GPS fix change between samples.
        // Store neither the USB identifier nor the raw device response here.
        let source = json!([
            VERSION,
            learn,
            margin_db,
            hz,
            s["adapter"],
            s["receive_profile"],
            s["device_identity"],
            s["rbw_requested_hz"],
            s["instrument_settings"],
            s["simulated"]
        ]);
        let mut sha = Sha256::new();
        let source = stable(&source).map_err(|e| e.to_string())?;
        write_canonical_to_sha256(&source, &mut sha, 0).map_err(|e| e.to_string())?;
        Ok(sha
            .finalize()
            .iter()
            .map(|byte| format!("{byte:02x}"))
            .collect())
    }
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Window {
    version: u8,
    signature: String,
    training: Vec<Vec<f64>>,
    bins: Vec<Bin>,
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Bin {
    center: f64,
    rise: f64,
    fall: Option<f64>,
    high: u8,
    low: u8,
}

impl Window {
    fn valid(&self, size: usize, learn: usize, confirmations: u8) -> bool {
        if self.bins.is_empty() {
            return (1..learn).contains(&self.training.len())
                && self.training.iter().all(|row| valid_levels(row, size));
        }
        self.training.is_empty()
            && self.bins.len() == size
            && self.bins.iter().all(|b| {
                (-400.0..=200.0).contains(&b.center)
                    && b.rise > b.center
                    && b.rise.is_finite()
                    && b.fall.is_none_or(|f| f < b.center && f.is_finite())
                    && b.high <= confirmations
                    && b.low <= confirmations
                    && (b.low == 0 || (b.fall.is_some() && b.high == 0))
            })
    }
}

fn median(row: &mut [f64]) -> f64 {
    let Middle { low, high, .. } = Middle::select(row);
    (low + high) * 0.5
}

fn column(rows: &[Vec<f64>], i: usize, out: &mut Vec<f64>) {
    out.clear();
    out.extend(rows.iter().map(|r| r[i]));
}

/// Fills `out` with up to eight values on each side of `i`.
fn neighbours(i: usize, width: usize, out: &mut Vec<f64>, value: impl Fn(usize) -> f64) {
    out.clear();
    out.extend((i.saturating_sub(8)..i).map(&value));
    out.extend((i + 1..(i + 9).min(width)).map(&value));
}

fn extremes(values: &[f64]) -> (f64, f64) {
    values
        .iter()
        .fold((values[0], values[0]), |(low, high), &v| {
            (
                if v.total_cmp(&low).is_lt() { v } else { low },
                if v.total_cmp(&high).is_gt() { v } else { high },
            )
        })
}

fn freeze(rows: &[Vec<f64>], margin_db: f64) -> Vec<Bin> {
    let mut bins = Vec::with_capacity(rows[0].len());
    let mut col = Vec::with_capacity(rows.len());
    for i in 0..rows[0].len() {
        column(rows, i, &mut col);
        let center = median(&mut col);
        let n = col.len();
        let (low, high) = extremes(&col);
        let steady = high - low <= 6.;
        // Like robust-city-v1, use upper envelope + max(margin, 3 robust sigmas).
        // In a short training run p95 would be the single largest sample. Trim
        // one maximum so one isolated pulse cannot blind this bin permanently.
        let rank = ((95 * n).div_ceil(100) - 1).min(n - 2);
        let upper = *col.select_nth_unstable_by(rank, f64::total_cmp).1;
        for x in &mut col {
            *x = (*x - center).abs();
        }
        let rise = upper + margin_db.max(3. * 1.4826 * median(&mut col));
        bins.push(Bin {
            center,
            rise,
            fall: steady.then_some(center - margin_db.max(6.)),
            high: 0,
            low: 0,
        });
    }
    // Flat, quiet bins are not established carriers. Require a stable
    // prominence over nearby frequencies, with at least two neighbours.
    let mut nearby = Vec::with_capacity(16);
    for i in 0..bins.len() {
        if bins[i].fall.is_none() {
            continue;
        }
        neighbours(i, bins.len(), &mut nearby, |j| bins[j].center);
        if nearby.len() < 2 || bins[i].center - median(&mut nearby) < 8. {
            bins[i].fall = None;
        }
    }
    bins
}

#[derive(Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
enum Kind {
    New,
    Persistent,
    Ended,
    Gone,
    Returned,
}

#[derive(Serialize)]
struct Event {
    kind: Kind,
    hz: u64,
    start_hz: u64,
    stop_hz: u64,
    level_dbm: f64,
    reference_dbm: f64,
    threshold_dbm: f64,
}

fn event(kind: Kind, span: Range<usize>, bins: &[Bin], frame: &Frame, hysteresis: f64) -> Event {
    let levels = &frame.levels;
    let hz = &frame.frequencies_hz;
    let mut peak = span.start;
    let score = |i: usize| match kind {
        Kind::Gone => bins[i].center - levels[i],
        Kind::Ended => bins[i].center,
        _ => levels[i] - bins[i].center,
    };
    for i in span.clone().skip(1) {
        if score(i) > score(peak) {
            peak = i;
        }
    }
    let bin = &bins[peak];
    let threshold_dbm = match kind {
        Kind::Gone => bin.fall.expect("only established carriers can disappear"),
        Kind::Returned => bin.fall.expect("only established carriers can return") + hysteresis,
        Kind::Ended => bin.rise - hysteresis,
        _ => bin.rise,
    };
    Event {
        kind,
        hz: hz[peak],
        start_hz: hz[span.start],
        stop_hz: hz[span.end - 1],
        level_dbm: levels[peak],
        reference_dbm: bin.center,
        threshold_dbm,
    }
}

fn regions(mask: &[bool]) -> impl Iterator<Item = Range<usize>> + '_ {
    let mut i = 0;
    std::iter::from_fn(move || {
        while i < mask.len() && !mask[i] {
            i += 1;
        }
        let first = i;
        while i < mask.len() && mask[i] {
            i += 1;
        }
        (i > first).then_some(first..i)
    })
}

/// Contiguous bins form one event. An overlapping region retains its age
/// while its edges move. A long-lived region emits no per-sweep reminders.
fn detect(bins: &mut [Bin], frame: &Frame, confirmations: u8, hysteresis: f64) -> Vec<Event> {
    let mut events = Vec::new();
    let mut active = vec![false; bins.len()];
    let mut changes = vec![None; bins.len()];
    for (i, b) in bins.iter_mut().enumerate() {
        let v = frame.levels[i];
        active[i] = v >= b.rise || (b.high > 0 && v >= b.rise - hysteresis);
        if let Some(limit) = b.fall {
            if b.low == confirmations {
                if v >= limit + hysteresis {
                    b.low = 0;
                    changes[i] = Some(Kind::Returned);
                }
            } else if v <= limit {
                b.low += 1;
                if b.low == confirmations {
                    changes[i] = Some(Kind::Gone);
                }
            } else {
                b.low = 0;
            }
        }
    }
    let mut i = 0;
    while i < bins.len() {
        let first = i;
        let kind = changes[i];
        while i < bins.len() && changes[i] == kind {
            i += 1;
        }
        if let Some(k) = kind {
            events.push(event(k, first..i, bins, frame, hysteresis));
        }
    }
    let mut next = vec![0; bins.len()];
    let previous: Vec<_> = bins.iter().map(|b| b.high > 0).collect();
    for span in regions(&previous) {
        if !active[span.clone()].contains(&true) {
            events.push(event(Kind::Ended, span, bins, frame, hysteresis));
        }
    }
    for span in regions(&active) {
        let age = bins[span.clone()].iter().map(|b| b.high).max().unwrap_or(0);
        next[span.clone()].fill((age + 1).min(confirmations));
        if age == 0 && !changes[span.clone()].contains(&Some(Kind::Returned)) {
            events.push(event(Kind::New, span, bins, frame, hysteresis));
        } else if age + 1 == confirmations {
            events.push(event(Kind::Persistent, span, bins, frame, hysteresis));
        }
    }
    for (b, age) in bins.iter_mut().zip(next) {
        b.high = age;
    }
    events
}

#[derive(Serialize)]
struct Report {
    state: Window,
    learned: usize,
    armed: bool,
    events: Vec<Event>,
    thresholds_dbm: Vec<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    quality: Option<Value>,
}

/// Apply one complete measurement of a single window. Save exactly the returned
/// `state` object for this window. On error retain the previous state unchanged.
/// `armed` becomes true at the end of learning; only subsequent sweeps can alert.
pub fn step(
    previous: Option<&str>,
    sweep: &str,
    learn: u32,
    margin_db: f64,
) -> Result<String, String> {
    advance(previous, sweep, learn, margin_db, false)
}

/// The longer desktop presets are opt-in. Retain the original Android limits
/// and serialized Field v1 state, including the device and settings signature.
pub fn site_step(
    previous: Option<&str>,
    sweep: &str,
    learn: u32,
    margin_db: f64,
) -> Result<String, String> {
    advance(previous, sweep, learn, margin_db, true)
}

fn advance(
    previous: Option<&str>,
    sweep: &str,
    learn: u32,
    margin_db: f64,
    site: bool,
) -> Result<String, String> {
    if !((4..=30).contains(&learn) || site && matches!(learn, 90 | 170))
        || !(3.0..=30.0).contains(&margin_db)
        || sweep.len() > MAX_BYTES
        || previous.is_some_and(|s| s.len() > if site { 4 * MAX_BYTES } else { MAX_BYTES })
    {
        return Err("Проверьте число проходов, порог охраны и размер данных".into());
    }
    let frame: Frame = serde_json::from_str(sweep).map_err(|_| "Некорректный спектр")?;
    let signature = frame.signature(learn, margin_db)?;
    let learn = learn as usize;
    let defaults = Parameters::default();
    let confirmations = defaults.confirmations as u8;
    let hysteresis = defaults.hysteresis_db.min(margin_db / 2.);
    let mut state = if let Some(json) = previous {
        let w: Window = serde_json::from_str(json).map_err(|_| "Повреждён профиль охраны")?;
        if w.version != VERSION || w.signature != signature {
            return Err(
                "Прибор, сетка или параметры охраны изменились. Соберите фон заново".into(),
            );
        }
        if !w.valid(frame.levels.len(), learn, confirmations) {
            return Err("Неверные размеры или значения профиля охраны".into());
        }
        w
    } else {
        Window {
            version: VERSION,
            signature,
            training: Vec::new(),
            bins: Vec::new(),
        }
    };
    let mut quality = None;
    let events = if state.bins.is_empty() {
        state.training.push(frame.levels);
        if state.training.len() == learn {
            state.bins = freeze(&state.training, margin_db);
            if site {
                quality = Some(site_quality(&state.training, &mut state.bins, margin_db));
            }
            state.training.clear();
        }
        vec![]
    } else {
        detect(&mut state.bins, &frame, confirmations, hysteresis)
    };
    let armed = !state.bins.is_empty();
    let learned = if armed { learn } else { state.training.len() };
    let thresholds_dbm = state.bins.iter().map(|b| b.rise).collect();
    serde_json::to_string(&Report {
        state,
        learned,
        armed,
        events,
        thresholds_dbm,
        quality,
    })
    .map_err(|e| e.to_string())
}

fn scatter(part: &[f64], mid: f64, scratch: &mut Vec<f64>) -> f64 {
    scratch.clear();
    scratch.extend(part.iter().map(|v| (v - mid).abs()));
    1.4826 * median(scratch)
}

// Measure local prominence per visit. A single transient during training
// should neither disqualify a reliable carrier nor create a new one.
fn site_quality(rows: &[Vec<f64>], bins: &mut [Bin], margin: f64) -> Value {
    let n = rows.len();
    let mut unstable_bins = 0;
    let mut occupancy = Vec::new();
    let mut recurrent = Vec::new();
    let mut spread = Vec::new();
    let mut minima = Vec::new();
    let mut maxima = Vec::new();
    let mut col = Vec::with_capacity(n);
    let mut scratch = Vec::with_capacity(n);
    let mut nearby = Vec::with_capacity(16);
    let mut visits = Vec::with_capacity(n);
    let width = bins.len();
    for (i, bin) in bins.iter_mut().enumerate() {
        column(rows, i, &mut col);
        let (left_half, right_half) = col.split_at_mut(n / 2);
        let right = median(right_half);
        let left = median(left_half);
        let overall = scatter(&col, bin.center, &mut scratch);
        let local = scatter(&col[..n / 2], left, &mut scratch).max(scatter(
            &col[n / 2..],
            right,
            &mut scratch,
        ));
        if (right - left).abs() > 6f64.max(3.0 * local) {
            unstable_bins += 1;
        }
        visits.clear();
        for (index, row) in rows.iter().enumerate() {
            neighbours(i, width, &mut nearby, |k| row[k]);
            if nearby.len() >= 2 && row[i] >= median(&mut nearby) + 8. {
                visits.push(index);
            }
        }
        let count = visits.len();
        bin.fall = (count * 12 >= 11 * n && overall <= 3.0).then_some(bin.center - margin.max(6.));
        // Sparse, bounded history in passes, not seconds. A low occupancy
        // peak must never qualify as a missing continuous carrier.
        if count >= 3 && count * 12 < 11 * n {
            let gaps = visits.windows(2).map(|v| v[1] - v[0]).collect::<Vec<_>>();
            recurrent.push(json!({"index":i, "first":visits[0]+1, "gaps":gaps}));
        }
        let (low, high) = extremes(&col);
        occupancy.push(count);
        spread.push((overall * 100.).round() / 100.);
        minima.push(low);
        maxima.push(high);
    }
    let stable = bins.iter().map(|b| b.fall.is_some()).collect::<Vec<_>>();
    let carriers = regions(&stable)
        .map(|span| {
            let mut peak = span.start;
            for i in span {
                if bins[i].center > bins[peak].center {
                    peak = i;
                }
            }
            json!({"index":peak,"hits":occupancy[peak]})
        })
        .collect::<Vec<_>>();
    json!({"unstable":unstable_bins*4>=width, "shifted_bins":unstable_bins,
           "reference_peaks":carriers,"recurrent":recurrent,
           "visits":n,"prominent":occupancy,"spread_db":spread,"min_dbm":minima,"max_dbm":maxima})
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::stats::testing::Rng;

    fn ref_median(row: &mut [f64]) -> f64 {
        row.sort_unstable_by(f64::total_cmp);
        (row[(row.len() - 1) / 2] + row[row.len() / 2]) * 0.5
    }

    fn ref_freeze(rows: &[Vec<f64>], margin_db: f64) -> Vec<Bin> {
        let mut bins = Vec::with_capacity(rows[0].len());
        for i in 0..rows[0].len() {
            let mut column: Vec<_> = rows.iter().map(|r| r[i]).collect();
            let center = ref_median(&mut column);
            let n = column.len();
            let steady = column[n - 1] - column[0] <= 6.;
            // Like robust-city-v1, use upper envelope + max(margin, 3 robust sigmas).
            // In a short training run p95 would be the single largest sample. Trim
            // one maximum so one isolated pulse cannot blind this bin permanently.
            let upper = column[((95 * n).div_ceil(100) - 1).min(n - 2)];
            for x in &mut column {
                *x = (*x - center).abs();
            }
            let rise = upper + margin_db.max(3. * 1.4826 * ref_median(&mut column));
            bins.push(Bin {
                center,
                rise,
                fall: steady.then_some(center - margin_db.max(6.)),
                high: 0,
                low: 0,
            });
        }
        // Flat, quiet bins are not established carriers. Require a stable
        // prominence over nearby frequencies, with at least two neighbours.
        for i in 0..bins.len() {
            if bins[i].fall.is_none() {
                continue;
            }
            let mut nearby: Vec<_> = (i.saturating_sub(8)..(i + 9).min(bins.len()))
                .filter(|&j| j != i)
                .map(|j| bins[j].center)
                .collect();
            if nearby.len() < 2 || bins[i].center - ref_median(&mut nearby) < 8. {
                bins[i].fall = None;
            }
        }
        bins
    }

    // Measure local prominence per visit. A single transient during training
    // should neither disqualify a reliable carrier nor create a new one.
    fn ref_site_quality(rows: &[Vec<f64>], bins: &mut [Bin], margin: f64) -> Value {
        let n = rows.len();
        let mut unstable_bins = 0;
        let mut occupancy = Vec::new();
        let mut recurrent = Vec::new();
        let mut spread = Vec::new();
        let mut minima = Vec::new();
        let mut maxima = Vec::new();
        let width = bins.len();
        for (i, bin) in bins.iter_mut().enumerate() {
            let mut col = rows.iter().map(|r| r[i]).collect::<Vec<_>>();
            let right = ref_median(&mut col[n / 2..]);
            let left = ref_median(&mut col[..n / 2]);
            let deviations = |part: &[f64], mid: f64| {
                1.4826 * ref_median(&mut part.iter().map(|v| (v - mid).abs()).collect::<Vec<_>>())
            };
            let scatter = deviations(&col, bin.center);
            let local = deviations(&col[..n / 2], left).max(deviations(&col[n / 2..], right));
            if (right - left).abs() > 6f64.max(3.0 * local) {
                unstable_bins += 1;
            }
            let visits = rows
                .iter()
                .enumerate()
                .filter(|(_, row)| {
                    let mut neighbors = (i.saturating_sub(8)..(i + 9).min(width))
                        .filter(|&k| k != i)
                        .map(|k| row[k])
                        .collect::<Vec<_>>();
                    neighbors.len() >= 2 && row[i] >= ref_median(&mut neighbors) + 8.
                })
                .map(|(index, _)| index)
                .collect::<Vec<_>>();
            let count = visits.len();
            bin.fall =
                (count * 12 >= 11 * n && scatter <= 3.0).then_some(bin.center - margin.max(6.));
            // Sparse, bounded history in passes, not seconds. A low occupancy
            // peak must never qualify as a missing continuous carrier.
            if count >= 3 && count * 12 < 11 * n {
                let gaps = visits.windows(2).map(|v| v[1] - v[0]).collect::<Vec<_>>();
                recurrent.push(json!({"index":i, "first":visits[0]+1, "gaps":gaps}));
            }
            col.sort_unstable_by(f64::total_cmp);
            occupancy.push(count);
            spread.push((scatter * 100.).round() / 100.);
            minima.push(col[0]);
            maxima.push(col[n - 1]);
        }
        let stable = bins.iter().map(|b| b.fall.is_some()).collect::<Vec<_>>();
        let carriers = regions(&stable)
            .map(|span| {
                let mut peak = span.start;
                for i in span {
                    if bins[i].center > bins[peak].center {
                        peak = i;
                    }
                }
                json!({"index":peak,"hits":occupancy[peak]})
            })
            .collect::<Vec<_>>();
        json!({"unstable":unstable_bins*4>=width, "shifted_bins":unstable_bins,
           "reference_peaks":carriers,"recurrent":recurrent,
           "visits":n,"prominent":occupancy,"spread_db":spread,"min_dbm":minima,"max_dbm":maxima})
    }

    fn training(rng: &mut Rng, n: usize, width: usize) -> Vec<Vec<f64>> {
        (0..n)
            .map(|visit| {
                (0..width)
                    .map(|i| {
                        let noise = -100. + 4. * rng.unit();
                        match i % 11 {
                            3 => noise + 30.,
                            5 if visit % 3 == 0 => noise + 20.,
                            7 if visit >= n / 2 => noise + 15.,
                            9 => -90.,
                            _ => noise,
                        }
                    })
                    .collect()
            })
            .collect()
    }

    fn encode(bins: &[Bin]) -> String {
        serde_json::to_string(bins).unwrap()
    }

    #[test]
    fn freeze_and_site_quality_match_sorting_reference() {
        let mut rng = Rng(21);
        for n in [4, 5, 12, 29, 30, 90] {
            for width in [2, 3, 9, 17, 64] {
                let rows = training(&mut rng, n, width);
                let mut actual = freeze(&rows, 6.);
                let mut expected = ref_freeze(&rows, 6.);
                assert_eq!(encode(&actual), encode(&expected));
                let quality = site_quality(&rows, &mut actual, 6.);
                let reference = ref_site_quality(&rows, &mut expected, 6.);
                assert_eq!(quality.to_string(), reference.to_string());
                assert_eq!(encode(&actual), encode(&expected));
            }
        }
    }

    #[test]
    fn freeze_trims_one_pulse_and_marks_only_steady_carriers() {
        let mut rows = vec![vec![-100.; 20]; 10];
        for row in &mut rows {
            row[10] = -60.;
        }
        rows[0][4] = -40.;
        let bins = freeze(&rows, 6.);
        assert_eq!(bins[4].rise, -94.);
        assert_eq!(bins[4].fall, None);
        assert_eq!(bins[10].fall, Some(-66.));
        assert_eq!(bins[0].fall, None);
    }

    #[test]
    fn site_quality_separates_steady_recurrent_and_shifted_bins() {
        let rows: Vec<Vec<f64>> = (0..12)
            .map(|visit| {
                let mut row = vec![-100.; 40];
                row[5] = -60.;
                if visit % 3 == 0 {
                    row[20] = -70.;
                }
                if visit >= 6 {
                    row[35] = -80.;
                }
                row
            })
            .collect();
        let mut bins = freeze(&rows, 6.);
        let quality = site_quality(&rows, &mut bins, 6.);
        assert_eq!(
            quality["reference_peaks"],
            json!([{"index": 5, "hits": 12}])
        );
        assert_eq!(
            quality["recurrent"][0],
            json!({"index": 20, "first": 1, "gaps": [3, 3, 3]})
        );
        assert_eq!(quality["shifted_bins"], 1);
        assert_eq!(quality["min_dbm"][20], -100.);
        assert_eq!(quality["max_dbm"][20], -70.);
    }
}
