//! Behaviour and invariants of the exceedance builders beyond the golden fixtures.

#[path = "kernel_support/mod.rs"]
mod support;

use ori_monitoring::exceedance::{
    MAX_COMPARISON_POINTS, MAX_KEPT_REGIONS, MaskBuilder, RelativeBuilder,
};
use ori_monitoring::python_canonical_json;
use serde_json::{Value, json};
use support::{OwnedSweep, Rng, START_HZ, STEP_HZ, grid, mask, noisy_levels};

const ORDER: &str = "Свипы периода должны идти в порядке времени начала";
const OWNER: &str = "Свипы периода принадлежат разным сеансам или потокам";

fn flat_mask() -> MaskBuilder {
    MaskBuilder::new(mask(&[(0, 0.0), (1_000_000_000, 0.0)])).unwrap()
}

fn series(rows: &[Vec<f64>]) -> Vec<OwnedSweep> {
    rows.iter()
        .enumerate()
        .map(|(i, levels)| OwnedSweep::new(i, &grid(levels.len()), levels.clone()))
        .collect()
}

fn masked(sweeps: &[OwnedSweep]) -> Value {
    let mut builder = flat_mask();
    for sweep in sweeps {
        builder.add(&sweep.input()).unwrap();
    }
    builder.finish(None, None, 10).unwrap().period
}

fn relative(sweeps: &[OwnedSweep], window: i64, margin: f64) -> Value {
    let mut builder = RelativeBuilder::new(window, margin);
    for sweep in sweeps {
        builder.add(&sweep.input()).unwrap();
    }
    builder
        .finish(None, None, 10, window, margin)
        .unwrap()
        .relative
}

fn count(value: &Value) -> u64 {
    value.as_u64().unwrap()
}

fn list(value: &Value) -> &Vec<Value> {
    value.as_array().unwrap()
}

/// `regions` single-point exceedances separated by quiet points.
fn comb(regions: usize, excess: f64) -> Vec<f64> {
    (0..regions * 2)
        .map(|i| if i % 2 == 0 { excess } else { -1.0 })
        .collect()
}

#[test]
fn full_heap_keeps_the_earliest_of_equal_regions() {
    let result = masked(&series(&[comb(600, 1.0), comb(600, 2.0), comb(600, 3.0)]));
    let kept = list(&result["regions"]["list"]);
    assert_eq!(count(&result["regions"]["count"]), 1800);
    assert_eq!(count(&result["regions"]["kept"]), MAX_KEPT_REGIONS as u64);
    assert_eq!(count(&result["registered"]["region_points"]), 1800);
    assert_eq!(kept.len(), MAX_KEPT_REGIONS);
    for (i, region) in kept.iter().enumerate() {
        let sweep = if i < 600 {
            "sweep-00000"
        } else {
            "sweep-00001"
        };
        assert_eq!(region["sweep_id"], sweep);
        assert_eq!(count(&region["offset_from"]), (i % 600 * 2) as u64);
    }
    // The peak survives although its region was evicted.
    assert_eq!(result["peak"]["sweep_id"], "sweep-00002");
    assert_eq!(result["peak"]["peak_excess_db"], 3.0);
    assert_eq!(count(&result["peak"]["offset_from"]), 0);
}

#[test]
fn wider_regions_evict_the_latest_narrow_ones() {
    let mut wide = vec![-1.0; 2000];
    wide[10..13].fill(1.0);
    wide[20..22].fill(1.0);
    let result = masked(&series(&[comb(1000, 5.0), wide]));
    let kept = list(&result["regions"]["list"]);
    assert_eq!(count(&kept[0]["points"]), 3);
    assert_eq!(count(&kept[1]["points"]), 2);
    assert_eq!(count(&kept[999]["offset_from"]), 997 * 2);
    assert_eq!(result["peak"]["sweep_id"], "sweep-00000");
}

#[test]
fn ties_after_rounding_keep_the_first_sweep() {
    let result = masked(&series(&[
        vec![2.0, -1.0],
        vec![2.000_000_1, -1.0],
        vec![1.0, -1.0],
    ]));
    let bin = &result["runs"][0]["bins"][0];
    assert_eq!(bin["sweep_id"], "sweep-00000");
    assert_eq!(bin["first_at"], "2026-12-07T00:00:00Z");
    assert_eq!(bin["last_at"], "2026-12-07T00:00:02Z");
    assert_eq!(count(&bin["exceeding"]), 3);
    assert_eq!(result["peak"]["sweep_id"], "sweep-00000");
}

#[test]
fn a_gain_visible_after_rounding_moves_the_peak() {
    let result = masked(&series(&[vec![2.000_000_4], vec![2.000_000_6]]));
    let bin = &result["runs"][0]["bins"][0];
    assert_eq!(bin["sweep_id"], "sweep-00001");
    assert_eq!(bin["max_excess_db"], 2.000_001);
}

#[test]
fn only_levels_strictly_above_the_line_count() {
    let result = masked(&series(&[vec![0.0, -0.0, 1e-9]]));
    assert_eq!(count(&result["registered"]["exceeding_samples"]), 1);
    assert_eq!(count(&result["runs"][0]["bins"][0]["offset"]), 2);

    let result = relative(
        &series(&[vec![-90.0, -84.0, -90.0, -90.0, -83.5, -90.0]]),
        5,
        6.0,
    );
    assert_eq!(count(&result["registered"]["exceeding_samples"]), 1);
    assert_eq!(result["peak"]["peak_hz"], START_HZ + 4 * STEP_HZ);
}

#[test]
fn each_grid_change_opens_a_run() {
    let result = masked(&series(&[vec![1.0, 1.0], vec![1.0], vec![1.0, -1.0]]));
    let runs = list(&result["runs"]);
    assert_eq!(runs.len(), 3);
    assert_eq!(count(&result["conditions"]["runs"]), 3);
    assert_eq!(count(&runs[2]["registered"]["exceeding_samples"]), 1);
    assert_eq!(count(&result["registered"]["samples"]), 5);
    assert_eq!(count(&result["registered"]["bins_with_exceedance"]), 4);
}

#[test]
fn grid_size_limit_is_inclusive() {
    let at_limit = series(&[vec![-1.0; MAX_COMPARISON_POINTS]]);
    let result = masked(&at_limit);
    assert_eq!(
        count(&result["registered"]["samples"]),
        MAX_COMPARISON_POINTS as u64
    );

    for points in [0, MAX_COMPARISON_POINTS + 1] {
        let sweep = OwnedSweep::new(0, &grid(points), vec![-1.0; points]);
        let error = flat_mask().add(&sweep.input()).unwrap_err();
        assert!(error.contains("не более 16384 точек"), "{error}");
    }
}

#[test]
fn nonfinite_and_mismatched_levels_are_refused() {
    for bad in [f64::NAN, f64::INFINITY, f64::NEG_INFINITY] {
        let sweep = OwnedSweep::new(0, &grid(3), vec![-90.0, bad, -90.0]);
        let error = RelativeBuilder::new(3, 6.0)
            .add(&sweep.input())
            .unwrap_err();
        assert!(error.contains("Уровни должны быть конечными"), "{error}");
        assert!(flat_mask().add(&sweep.input()).is_err());
    }
    let sweep = OwnedSweep::new(0, &grid(3), vec![-90.0; 2]);
    assert!(flat_mask().add(&sweep.input()).is_err());

    let sweep = OwnedSweep::new(
        0,
        &grid(5),
        vec![f64::MIN, f64::MIN, f64::MAX, f64::MIN, f64::MIN],
    );
    let error = RelativeBuilder::new(5, 0.0)
        .add(&sweep.input())
        .unwrap_err();
    assert!(error.contains("конечный числовой диапазон"), "{error}");
}

#[test]
fn invalid_windows_are_refused_without_panicking() {
    let sweep = OwnedSweep::new(0, &grid(5), vec![-90.0; 5]);
    for window in [i64::MIN, -3, -1, 0, 1, 2, 4, 102, 103, i64::MAX] {
        let error = RelativeBuilder::new(window, 6.0)
            .add(&sweep.input())
            .unwrap_err();
        assert!(error.contains("window_points"), "{window}: {error}");
    }
}

#[test]
fn order_and_owner_errors_take_precedence() {
    let mut builder = flat_mask();
    let first = OwnedSweep::new(5, &grid(3), vec![1.0; 3]);
    builder.add(&first.input()).unwrap();

    let mut earlier = OwnedSweep::new(4, &grid(3), vec![f64::NAN; 3]);
    earlier.session = "other".to_owned();
    assert_eq!(builder.add(&earlier.input()).unwrap_err(), ORDER);
    assert_eq!(builder.add(&first.input()).unwrap_err(), ORDER);

    let mut foreign = OwnedSweep::new(6, &grid(3), vec![f64::NAN; 3]);
    foreign.session = "other".to_owned();
    assert_eq!(builder.add(&foreign.input()).unwrap_err(), OWNER);

    // Equal start times are ordered by sweep id.
    let mut same_time = first.clone();
    same_time.id = "sweep-00005b".to_owned();
    builder.add(&same_time.input()).unwrap();
    let result = builder.finish(None, None, 10).unwrap().period;
    assert_eq!(count(&result["conditions"]["sweeps"]), 2);
}

#[test]
fn finish_refuses_empty_periods_and_oversized_boundaries() {
    assert!(flat_mask().finish(None, None, 0).is_err());
    let mut builder = flat_mask();
    builder
        .add(&OwnedSweep::new(0, &grid(1), vec![1.0]).input())
        .unwrap();
    assert!(builder.finish(None, None, u64::MAX).is_err());
}

fn assert_consistent(result: &Value, sweeps: &[OwnedSweep]) {
    let total = &result["registered"];
    let (mut exceeding, mut samples, mut bins, mut regions) = (0, 0, 0, 0);
    for run in list(&result["runs"]) {
        let registered = &run["registered"];
        let entries = list(&run["bins"]);
        let sum: u64 = entries.iter().map(|bin| count(&bin["exceeding"])).sum();
        assert_eq!(sum, count(&registered["exceeding_samples"]));
        assert_eq!(
            entries.len() as u64,
            count(&registered["bins_with_exceedance"])
        );
        assert_eq!(
            count(&registered["samples"]),
            count(&run["sweeps"]) * count(&run["points"])
        );
        for pair in entries.windows(2) {
            let (a, b) = (count(&pair[0]["exceeding"]), count(&pair[1]["exceeding"]));
            assert!(a > b || (a == b && count(&pair[0]["offset"]) < count(&pair[1]["offset"])));
        }
        exceeding += sum;
        samples += count(&registered["samples"]);
        bins += entries.len() as u64;
        regions += count(&registered["regions"]);
    }
    assert_eq!(exceeding, count(&total["exceeding_samples"]));
    assert_eq!(samples, count(&total["samples"]));
    assert_eq!(
        samples,
        sweeps.iter().map(|s| s.levels.len() as u64).sum::<u64>()
    );
    assert_eq!(bins, count(&total["bins_with_exceedance"]));
    assert_eq!(regions, count(&total["regions"]));
    assert_eq!(regions, count(&result["regions"]["count"]));

    let kept = list(&result["regions"]["list"]);
    assert_eq!(kept.len() as u64, regions.min(MAX_KEPT_REGIONS as u64));
    assert!(
        kept.windows(2)
            .all(|w| count(&w[0]["points"]) >= count(&w[1]["points"]))
    );
    assert_eq!(result["peak"].is_null(), regions == 0);
    if regions > 0 {
        let peak = result["peak"]["peak_excess_db"].as_f64().unwrap();
        for run in list(&result["runs"]) {
            for bin in list(&run["bins"]) {
                assert!(bin["max_excess_db"].as_f64().unwrap() <= peak);
            }
        }
    }
}

fn generated(seed: u64) -> Vec<OwnedSweep> {
    let mut rng = Rng(seed);
    let mut points = 3 + rng.below(200);
    (0..5 + rng.below(20))
        .map(|i| {
            if rng.below(6) == 0 {
                points = 3 + rng.below(200);
            }
            let carriers = rng.below(points / 2 + 1);
            let mut sweep =
                OwnedSweep::new(i, &grid(points), noisy_levels(&mut rng, points, carriers));
            if rng.below(5) == 0 {
                sweep.settings = json!({"adapter": "other"});
            }
            sweep
        })
        .collect()
}

#[test]
fn generated_periods_are_consistent_and_reproducible() {
    for seed in 0..25 {
        let sweeps = generated(seed);
        let window = 3 + 2 * (seed as i64 * 7 % 50);
        let result = relative(&sweeps, window, 3.0);
        assert_consistent(&result, &sweeps);
        assert_eq!(
            python_canonical_json(&result).unwrap(),
            python_canonical_json(&relative(&sweeps, window, 3.0)).unwrap()
        );

        let mut builder = MaskBuilder::new(mask(&[
            (START_HZ, -98.0),
            (START_HZ + 300 * STEP_HZ, -90.0),
        ]))
        .unwrap();
        for sweep in &sweeps {
            builder.add(&sweep.input()).unwrap();
        }
        assert_consistent(&builder.finish(None, None, 10).unwrap().period, &sweeps);
    }
}

#[test]
fn larger_margin_never_adds_exceedances() {
    let per_bin = |result: &Value| {
        let mut counts = vec![0; 300];
        for bin in list(&result["runs"][0]["bins"]) {
            counts[count(&bin["offset"]) as usize] = count(&bin["exceeding"]);
        }
        counts
    };
    for seed in 0..10 {
        let mut rng = Rng(100 + seed);
        let rows: Vec<_> = (0..10).map(|_| noisy_levels(&mut rng, 300, 40)).collect();
        let sweeps = series(&rows);
        let mut previous = per_bin(&relative(&sweeps, 21, 0.0));
        for margin in [1.5, 4.0, 10.0, 25.0, 120.0] {
            let current = per_bin(&relative(&sweeps, 21, margin));
            assert!(
                current
                    .iter()
                    .zip(&previous)
                    .all(|(now, before)| now <= before)
            );
            previous = current;
        }
        assert!(previous.iter().all(|&c| c == 0));
    }
}

#[test]
fn long_runs_keep_the_identities_their_bins_refer_to() {
    let mut rng = Rng(7);
    let points = 24;
    let rows: Vec<Vec<f64>> = (0..3_000)
        .map(|i| {
            (0..points)
                .map(|p| {
                    // Later bins start later, so their first sweeps differ.
                    if i < p * 50 || (p > 0 && rng.below(4) != 0) {
                        -1.0
                    } else {
                        1.0 + rng.below(200) as f64
                    }
                })
                .collect()
        })
        .collect();
    let sweeps = series(&rows);
    let result = masked(&sweeps);
    let bins = list(&result["runs"][0]["bins"]);
    assert_eq!(bins.len(), points);
    for bin in bins {
        let offset = count(&bin["offset"]) as usize;
        let hits: Vec<&OwnedSweep> = sweeps.iter().filter(|s| s.levels[offset] > 0.0).collect();
        let peak = hits.iter().fold(hits[0], |best, s| {
            if s.levels[offset] > best.levels[offset] {
                s
            } else {
                best
            }
        });
        assert_eq!(count(&bin["exceeding"]), hits.len() as u64);
        assert_eq!(bin["max_excess_db"], peak.levels[offset]);
        assert_eq!(bin["sweep_id"], peak.id.as_str());
        assert_eq!(bin["first_at"], hits[0].started_at.as_str());
        assert_eq!(bin["last_at"], hits[hits.len() - 1].started_at.as_str());
    }
}
