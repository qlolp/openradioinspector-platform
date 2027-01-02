//! Deterministic multi-channel scalar simulator.
use crate::{
    ChannelDescriptor, ChannelKind, Driver, DriverDescriptor, DriverFuture, DriverInstance,
    DriverRole, InstanceConfig, Interval, OpenContext, PollContext, Quality, Sample, ScalarReading,
    SensorResult, SettingDescriptor, Validation, check_config,
};
use chrono::{DateTime, SecondsFormat};
use serde_json::{Value, json};
use std::time::{SystemTime, UNIX_EPOCH};

pub const SCALAR_SIMULATOR_ID: &str = "scalar-sim";
const DEFAULT_CYCLE: u64 = 60;
/// Every Nth humidity reading is marked degraded so clients show the state.
const DEGRADED_EVERY: u64 = 20;

pub struct ScalarSimulator(DriverDescriptor);

impl Default for ScalarSimulator {
    fn default() -> Self {
        let channel = |id, title, unit, quantity: &str| ChannelDescriptor {
            quantity: Some(quantity.into()),
            ..ChannelDescriptor::new(id, title, ChannelKind::Scalar, unit)
        };
        let mut d = DriverDescriptor::new(
            SCALAR_SIMULATOR_ID,
            "Scalar sensor simulator",
            DriverRole::Sensor,
            "°C",
        );
        d.description = "Synthetic temperature, humidity and supply voltage".into();
        d.simulated = true;
        d.validation = Validation::Synthetic;
        d.channels = vec![
            channel("temperature", "Temperature", "°C", "temperature"),
            channel("humidity", "Relative humidity", "%", "relative_humidity"),
            channel("voltage", "Supply voltage", "V", "voltage"),
        ];
        d.settings = vec![
            SettingDescriptor::integer("seed", "Random seed", 0, 1_000_000).default_value(0),
            SettingDescriptor::integer("cycle_samples", "Samples per cycle", 4, 100_000)
                .default_value(DEFAULT_CYCLE),
        ];
        d.capabilities = vec!["scalar".into()];
        Self(d)
    }
}

impl Driver for ScalarSimulator {
    fn descriptor(&self) -> &DriverDescriptor {
        &self.0
    }
    fn validate(&self, config: &InstanceConfig) -> SensorResult<()> {
        check_config(&self.0, config)
    }
    fn open<'a>(&'a self, context: OpenContext) -> DriverFuture<'a, Box<dyn DriverInstance>> {
        Box::pin(async move {
            self.validate(&context.config)?;
            let read = |key: &str, default| {
                context
                    .config
                    .settings
                    .get(key)
                    .and_then(Value::as_u64)
                    .unwrap_or(default)
            };
            Ok(Box::new(Running {
                seed: read("seed", 0),
                cycle: read("cycle_samples", DEFAULT_CYCLE),
                tick: 0,
            }) as Box<dyn DriverInstance>)
        })
    }
}

struct Running {
    seed: u64,
    cycle: u64,
    tick: u64,
}

fn now() -> String {
    let micros = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map_or(0, |d| d.as_micros() as i64);
    DateTime::from_timestamp_micros(micros)
        .unwrap_or_default()
        .to_rfc3339_opts(SecondsFormat::Micros, true)
}

fn round(value: f64, scale: f64) -> f64 {
    (value * scale).round() / scale
}

impl Running {
    fn noise(&self, channel: u64) -> f64 {
        let mut x = (self.seed << 40) ^ (channel << 32) ^ self.tick;
        x = x.wrapping_add(0x9E37_79B9_7F4A_7C15);
        x = (x ^ (x >> 30)).wrapping_mul(0xBF58_476D_1CE4_E5B9);
        x = (x ^ (x >> 27)).wrapping_mul(0x94D0_49BB_1331_11EB);
        x ^= x >> 31;
        (x >> 11) as f64 / (1u64 << 53) as f64 * 2.0 - 1.0
    }
}

impl DriverInstance for Running {
    fn poll<'a>(&'a mut self, context: PollContext) -> DriverFuture<'a, Sample> {
        Box::pin(async move {
            (context.check)()?;
            let started_at = now();
            let phase = (self.tick % self.cycle) as f64 / self.cycle as f64
                + (self.seed % 360) as f64 / 360.0;
            let wave = (phase * std::f64::consts::TAU).sin();
            let humidity = if self.tick % DEGRADED_EVERY == DEGRADED_EVERY - 1 {
                Quality::Degraded
            } else {
                Quality::Good
            };
            let values = [
                (
                    "temperature",
                    round(22.0 + 3.0 * wave + 0.2 * self.noise(0), 100.0),
                    "°C",
                    Quality::Good,
                ),
                (
                    "humidity",
                    round(45.0 - 8.0 * wave + 0.8 * self.noise(1), 10.0),
                    "%",
                    humidity,
                ),
                (
                    "voltage",
                    round(12.2 + 0.3 * wave + 0.03 * self.noise(2), 1000.0),
                    "V",
                    Quality::Good,
                ),
            ];
            self.tick += 1;
            let interval = Interval {
                ended_at: now().max(started_at.clone()),
                started_at,
            };
            Ok(Sample::Scalar(
                values
                    .into_iter()
                    .map(|(channel, value, unit, quality)| ScalarReading {
                        channel: channel.into(),
                        value,
                        unit: unit.into(),
                        interval: interval.clone(),
                        quality,
                    })
                    .collect(),
            ))
        })
    }
    fn status(&self) -> Value {
        json!({"samples": self.tick, "seed": self.seed})
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::{sync::Arc, time::Duration};

    async fn run(seed: u64) -> Vec<Vec<ScalarReading>> {
        let driver = ScalarSimulator::default();
        crate::Registry::new()
            .register(ScalarSimulator::default())
            .unwrap();
        let mut instance = driver
            .open(OpenContext {
                config: InstanceConfig {
                    instance_id: "i".into(),
                    driver_id: SCALAR_SIMULATOR_ID.into(),
                    role: DriverRole::Sensor,
                    unit: "°C".into(),
                    endpoint: None,
                    settings: [("seed".to_owned(), json!(seed))].into(),
                },
                transport: None,
            })
            .await
            .unwrap();
        let mut out = Vec::new();
        for _ in 0..DEGRADED_EVERY {
            let sample = instance
                .poll(PollContext {
                    period: Duration::ZERO,
                    window: None,
                    check: Arc::new(|| Ok(())),
                })
                .await
                .unwrap();
            sample.check(driver.descriptor()).unwrap();
            let Sample::Scalar(mut readings) = sample else {
                panic!("scalar sample expected")
            };
            for r in &mut readings {
                r.interval = Interval {
                    started_at: String::new(),
                    ended_at: String::new(),
                };
            }
            out.push(readings);
        }
        out
    }

    #[tokio::test]
    async fn output_is_deterministic_and_valid() {
        let first = run(7).await;
        assert_eq!(first, run(7).await);
        assert_ne!(first, run(8).await);
        assert_eq!(first[0][1].quality, Quality::Good);
        assert_eq!(first[19][1].quality, Quality::Degraded);
    }
}
