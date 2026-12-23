//! A single finer ZS407 revisit is supporting evidence. Its different RBW
//! precludes testing the overview's dBm threshold or advancing its tracker.
use serde_json::{Value, json};

const MIN_HZ: u64 = 100_000;
const MAX_HZ: u64 = 6_000_000_000;
const STEP_HZ: u64 = 30_000;
const POINTS: usize = 161;
const SPAN_HZ: u64 = (POINTS - 1) as u64 * STEP_HZ;
// Never assign a maximum belonging to the next 599,990 Hz overview cell.
const HALF_CELL_HZ: u64 = 599_990 / 2;
const MIN_RISE_DB: f64 = 8.0;

fn report(status: &str) -> Value {
    json!({"version":1,"status":status,"step_hz":STEP_HZ})
}

// A second maximum can still be joined to the first above the noise cut.
// Walk away from the maximum and look for a pronounced rise after a dip.
fn second_peak(mut levels: impl Iterator<Item = f64>) -> bool {
    let mut low = f64::INFINITY;
    levels.any(|v| {
        low = low.min(v);
        v >= low + MIN_RISE_DB
    })
}

/// Describe the observed peak near `target_hz`, never the transmitter.
/// Width is the visible span of contiguous above-cut samples, in Hz. Omit
/// it when either edge is clipped or fewer than three samples are resolved.
pub fn analyze(target_hz: u64, hz: &[u64], levels: &[f64]) -> Value {
    let start = target_hz
        .saturating_sub(SPAN_HZ / 2)
        .clamp(MIN_HZ, MAX_HZ - SPAN_HZ);
    if !(MIN_HZ..=MAX_HZ).contains(&target_hz)
        || hz.len() != POINTS
        || levels.len() != POINTS
        || hz
            .iter()
            .enumerate()
            .any(|(i, &f)| f != start + i as u64 * STEP_HZ)
        || levels.iter().any(|v| !(-400.0..=200.0).contains(v))
    {
        return report("unavailable");
    }

    // Estimate the floor and three robust sigmas on this fine grid only.
    // Both medians have odd length. A flat floor still requires 8 dB.
    let mut row = levels.to_vec();
    let floor = *row.select_nth_unstable_by(POINTS / 2, f64::total_cmp).1;
    for v in &mut row {
        *v = (*v - floor).abs();
    }
    let mad = *row.select_nth_unstable_by(POINTS / 2, f64::total_cmp).1;
    let cut = floor + MIN_RISE_DB.max(3.0 * 1.4826 * mad);

    let near = |i: usize| hz[i].abs_diff(target_hz) <= HALF_CELL_HZ;
    let mut candidates = (0..POINTS).filter(|&i| near(i) && levels[i] >= cut);
    let Some(seed) = candidates.next() else {
        return report("not_seen");
    };

    // Expand beyond the association gate so the gate itself cannot turn a
    // neighbour's shoulder into a local peak or truncate a wide excursion.
    let mut left = seed;
    let mut right = seed;
    while left > 0 && levels[left - 1] >= cut {
        left -= 1;
    }
    while right + 1 < POINTS && levels[right + 1] >= cut {
        right += 1;
    }
    let peak = (left..=right)
        .max_by(|&a, &b| {
            levels[a]
                .total_cmp(&levels[b])
                .then_with(|| hz[b].abs_diff(target_hz).cmp(&hz[a].abs_diff(target_hz)))
        })
        .expect("region contains seed");
    if !near(peak)
        || candidates.any(|i| i > right)
        || second_peak(levels[left..=peak].iter().rev().copied())
        || second_peak(levels[peak..=right].iter().copied())
    {
        return report("ambiguous");
    }

    let mut result = report("peak");
    result["peak_hz"] = json!(hz[peak]);
    result["peak_dbm"] = json!(levels[peak]);
    if left > 0 && right + 1 < POINTS && right - left >= 2 {
        let span = hz[right] - hz[left];
        result["width_hz"] = json!(span);
        result["shape"] = json!(match span {
            0..=180_000 => "compact",
            180_001..1_000_000 => "band",
            _ => "broad",
        });
    }
    result
}

#[cfg(test)]
mod tests {
    use super::*;

    const TARGET: u64 = 100_000_000;
    const QUIET: [f64; POINTS] = [-100.; POINTS];

    fn grid(start: u64) -> [u64; POINTS] {
        std::array::from_fn(|i| start + i as u64 * STEP_HZ)
    }

    fn inspect(levels: &[f64]) -> Value {
        analyze(TARGET, &grid(TARGET - 2_400_000), levels)
    }

    #[test]
    fn local_maximum_ignores_stronger_neighbours_and_tracks_the_local_floor() {
        let mut levels = QUIET;
        levels[90] = -35.; // 300 kHz away, just outside this overview cell.
        assert_eq!(inspect(&levels), report("not_seen"));
        levels[82..85].copy_from_slice(&[-85., -72., -83.]);
        let peak = inspect(&levels);
        assert_eq!(peak["status"], "peak");
        assert_eq!(peak["peak_hz"], TARGET + 90_000);
        assert_eq!(peak["peak_dbm"], -72.);
        assert_eq!(peak["width_hz"], 60_000);
        assert_eq!(peak["shape"], "compact");
        let shifted = inspect(&levels.map(|v| v + 23.));
        assert_eq!(shifted["peak_hz"], peak["peak_hz"]);
        assert_eq!(shifted["peak_dbm"], -49.);
        assert_eq!(shifted["width_hz"], peak["width_hz"]);
    }

    #[test]
    fn elevated_or_variable_floor_does_not_establish_a_peak() {
        assert_eq!(inspect(&[-55.; POINTS]), report("not_seen"));
        let mut noisy = std::array::from_fn::<_, POINTS, _>(|i| [-104., -100., -96.][i % 3]);
        noisy[80] = -90.; // Above minimum prominence, below three robust sigmas.
        assert_eq!(inspect(&noisy), report("not_seen"));
    }

    #[test]
    fn multiple_peaks_and_neighbouring_shoulders_are_ambiguous() {
        let mut levels = QUIET;
        levels[78] = -70.;
        levels[82] = -60.;
        assert_eq!(inspect(&levels), report("ambiguous"));
        levels[79..82].fill(-85.);
        assert_eq!(inspect(&levels), report("ambiguous"));
        levels.reverse();
        assert_eq!(inspect(&levels), report("ambiguous"));
        let mut shoulder = QUIET;
        shoulder[88..91].copy_from_slice(&[-82., -76., -65.]);
        assert_eq!(inspect(&shoulder), report("ambiguous"));
    }

    #[test]
    fn flat_top_is_measured_at_nearest_sample_and_span_requires_resolved_edges() {
        for (radius, shape) in [(3, "compact"), (4, "band"), (17, "broad")] {
            let mut levels = QUIET;
            levels[80 - radius..=80 + radius].fill(-70.);
            let peak = inspect(&levels);
            assert_eq!(peak["peak_hz"], TARGET);
            assert_eq!(peak["width_hz"], 2 * radius as u64 * STEP_HZ);
            assert_eq!(peak["shape"], shape);
        }
        for count in [1, 2] {
            let mut levels = QUIET;
            levels[80..80 + count].fill(-70.);
            let peak = inspect(&levels);
            assert_eq!(peak["status"], "peak");
            assert!(peak.get("width_hz").is_none() && peak.get("shape").is_none());
        }
    }

    #[test]
    fn shifted_windows_at_both_hardware_edges_omit_clipped_span() {
        let mut levels = QUIET;
        levels[..5].fill(-65.);
        for (target, start) in [(MIN_HZ, MIN_HZ), (MAX_HZ, MAX_HZ - SPAN_HZ)] {
            let peak = analyze(target, &grid(start), &levels);
            assert_eq!(peak["status"], "peak");
            assert_eq!(peak["peak_hz"], target);
            assert!(peak.get("width_hz").is_none() && peak.get("shape").is_none());
            levels.reverse();
        }
    }

    #[test]
    fn malformed_input_is_unavailable_instead_of_a_miss() {
        let mut hz = grid(TARGET - SPAN_HZ / 2);
        let bad = report("unavailable");
        for target in [0, TARGET - 1, u64::MAX] {
            assert_eq!(analyze(target, &hz, &QUIET), bad);
        }
        assert_eq!(analyze(TARGET, &hz[1..], &QUIET), bad);
        assert_eq!(inspect(&QUIET[..160]), bad);
        for sample in [f64::NAN, f64::INFINITY, -401., 201.] {
            let mut levels = QUIET;
            levels[80] = sample;
            assert_eq!(inspect(&levels), bad);
        }
        hz[40] += 1;
        assert_eq!(analyze(TARGET, &hz, &QUIET), bad);
    }
}
