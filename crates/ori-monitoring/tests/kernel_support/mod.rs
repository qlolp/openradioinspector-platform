//! Deterministic synthetic sweeps shared by the kernel tests and benchmark.
#![allow(dead_code)]

use ori_monitoring::period::PeriodSweepInput;
use serde_json::{Value, json};

pub const START_HZ: i64 = 100_000_000;
pub const STEP_HZ: i64 = 10_000;
const EPOCH_US: i64 = 1_796_601_600_000_000; // 2026-12-07T00:00:00Z

/// SplitMix64: small, seedable and identical on every platform.
pub struct Rng(pub u64);

impl Rng {
    pub fn next(&mut self) -> u64 {
        self.0 = self.0.wrapping_add(0x9E37_79B9_7F4A_7C15);
        let mut z = self.0;
        z = (z ^ (z >> 30)).wrapping_mul(0xBF58_476D_1CE4_E5B9);
        z = (z ^ (z >> 27)).wrapping_mul(0x94D0_49BB_1331_11EB);
        z ^ (z >> 31)
    }

    pub fn below(&mut self, bound: usize) -> usize {
        (self.next() % bound as u64) as usize
    }

    pub fn unit(&mut self) -> f64 {
        (self.next() >> 11) as f64 / (1u64 << 53) as f64
    }
}

pub fn grid(points: usize) -> Vec<i64> {
    (0..points as i64).map(|i| START_HZ + i * STEP_HZ).collect()
}

/// Noise around -100 dBm with a few narrow carriers.
pub fn noisy_levels(rng: &mut Rng, points: usize, carriers: usize) -> Vec<f64> {
    let mut levels: Vec<f64> = (0..points).map(|_| -103.0 + 6.0 * rng.unit()).collect();
    for _ in 0..carriers {
        let start = rng.below(points);
        let width = 1 + rng.below(4);
        let rise = 8.0 + 30.0 * rng.unit();
        for level in levels.iter_mut().skip(start).take(width) {
            *level += rise;
        }
    }
    levels
}

pub fn mask(vertices: &[(i64, f64)]) -> Value {
    json!({
        "format": "openradioinspector-spectral-mask",
        "format_version": 1,
        "name": "Synthetic",
        "frequency_unit": "Hz",
        "level_unit": "dBm",
        "interpolation": "linear_dbm",
        "vertices": vertices
            .iter()
            .map(|(hz, limit)| json!({"frequency_hz": hz, "limit_dbm": limit}))
            .collect::<Vec<_>>(),
    })
}

fn stamp(seconds: usize, half: bool) -> String {
    let (h, m, s) = (seconds / 3600 % 24, seconds / 60 % 60, seconds % 60);
    let fraction = if half { ".500000" } else { "" };
    format!("2026-12-07T{h:02}:{m:02}:{s:02}{fraction}Z")
}

#[derive(Clone)]
pub struct OwnedSweep {
    pub id: String,
    pub session: String,
    pub started_us: i64,
    pub started_at: String,
    pub ended_at: String,
    pub grid: Vec<i64>,
    pub levels: Vec<f64>,
    pub settings: Value,
}

impl OwnedSweep {
    pub fn new(index: usize, grid: &[i64], levels: Vec<f64>) -> Self {
        Self {
            id: format!("sweep-{index:05}"),
            session: "session".to_owned(),
            started_us: EPOCH_US + index as i64 * 1_000_000,
            started_at: stamp(index, false),
            ended_at: stamp(index, true),
            grid: grid.to_vec(),
            levels,
            settings: json!({"adapter": "synthetic", "rbw_hz": 10_000}),
        }
    }

    pub fn input(&self) -> PeriodSweepInput<'_> {
        PeriodSweepInput {
            id: &self.id,
            session_id: &self.session,
            stream_id: "stream",
            started_us: self.started_us,
            started_at: &self.started_at,
            ended_us: self.started_us + 500_000,
            ended_at: &self.ended_at,
            frequencies_hz: &self.grid,
            levels: &self.levels,
            settings: &self.settings,
            sha256: [self.started_us as u8; 32],
        }
    }
}
