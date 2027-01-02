//! Timing and output digest of the monitoring kernels on synthetic sweeps.
//!
//! `cargo run --release -p ori-monitoring --example kernel_bench`
//!
//! The digest must stay the same across optimizations. Timings depend on the
//! host and are not a CI gate.

#[path = "../tests/kernel_support/mod.rs"]
mod support;

use ori_monitoring::archive_baseline::{BaselineBuilder, validate_baseline_request};
use ori_monitoring::exceedance::{MaskBuilder, RelativeBuilder};
use ori_monitoring::field_guard::site_step;
use ori_monitoring::journal::hex_lower;
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::hint::black_box;
use std::time::Instant;
use support::{OwnedSweep, Rng, START_HZ, STEP_HZ, grid, mask, noisy_levels};

const RUNS: usize = 7;

fn measure(name: &str, mut kernel: impl FnMut() -> String) {
    let expected = kernel();
    let mut times: Vec<f64> = (0..RUNS)
        .map(|_| {
            let started = Instant::now();
            let output = black_box(kernel());
            let elapsed = started.elapsed().as_secs_f64() * 1000.0;
            assert_eq!(output, expected, "{name} is not deterministic");
            elapsed
        })
        .collect();
    times.sort_by(f64::total_cmp);
    let digest = hex_lower(&Sha256::digest(expected.as_bytes()));
    println!("{name:<28} {:>10.2} ms  {}", times[RUNS / 2], &digest[..16]);
}

fn sweeps(count: usize, points: usize, carriers: usize) -> Vec<OwnedSweep> {
    let mut rng = Rng(42);
    let grid = grid(points);
    (0..count)
        .map(|i| OwnedSweep::new(i, &grid, noisy_levels(&mut rng, points, carriers)))
        .collect()
}

fn relative(sweeps: &[OwnedSweep], window: i64) -> String {
    let mut builder = RelativeBuilder::new(window, 6.0);
    for sweep in sweeps {
        builder.add(&sweep.input()).unwrap();
    }
    builder
        .finish(None, None, 1000, window, 6.0)
        .unwrap()
        .relative
        .to_string()
}

fn masked(sweeps: &[OwnedSweep], mask: &Value) -> String {
    let mut builder = MaskBuilder::new(mask.clone()).unwrap();
    for sweep in sweeps {
        builder.add(&sweep.input()).unwrap();
    }
    builder.finish(None, None, 1000).unwrap().period.to_string()
}

fn frame(grid: &[i64], levels: &[f64]) -> String {
    json!({
        "frequencies_hz": grid,
        "levels": levels,
        "level_unit": "dBm",
        "settings": {
            "receive_profile": "synthetic",
            "device_identity": {"deviceid": "bench"},
            "rbw_requested_hz": 10_000,
        },
    })
    .to_string()
}

fn main() {
    let sparse = sweeps(40, 4096, 20);
    measure("relative w=21", || relative(&sparse, 21));
    measure("relative w=101", || relative(&sparse[..10], 101));
    let dense = sweeps(40, 4096, 1500);
    measure("relative w=21 dense", || relative(&dense, 21));

    let vertices: Vec<(i64, f64)> = (0..64)
        .map(|i| (START_HZ + i * 65 * STEP_HZ, -94.0 + (i % 5) as f64))
        .collect();
    let line = mask(&vertices);
    measure("mask", || masked(&sparse, &line));
    measure("mask dense", || masked(&dense, &line));

    let history = sweeps(600, 4096, 20);
    let request = validate_baseline_request(&json!({
        "baseline_until": "2026-12-07T00:08:20Z",
        "increase_db": 6,
    }))
    .unwrap();
    measure("archive baseline", || {
        let mut builder = BaselineBuilder::new(request.increase_db);
        for sweep in &history[..500] {
            builder.add_baseline(&sweep.input()).unwrap();
        }
        for sweep in &history[500..] {
            builder.add_observed(&sweep.input()).unwrap();
        }
        serde_json::to_string(&builder.finish(&request, 1000).unwrap()).unwrap()
    });

    // Only the step that freezes the reference is timed.
    let mut rng = Rng(7);
    let field = grid(290);
    let mut frames = (0..170).map(|i| {
        let mut levels = noisy_levels(&mut rng, 290, 3);
        levels[50] = -60.0;
        if i % 4 == 0 {
            levels[120] = -70.0;
        }
        frame(&field, &levels)
    });
    let mut state: Option<String> = None;
    for sweep in frames.by_ref().take(169) {
        let report: Value =
            serde_json::from_str(&site_step(state.as_deref(), &sweep, 170, 6.0).unwrap()).unwrap();
        state = Some(report["state"].to_string());
    }
    let last = frames.next().unwrap();
    measure("site guard freeze", || {
        site_step(state.as_deref(), &last, 170, 6.0).unwrap()
    });
}
