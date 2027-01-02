use crate::{ChannelKind, DriverDescriptor, SensorResult, invalid};
use chrono::{DateTime, FixedOffset};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::collections::BTreeSet;

/// UTC measurement interval in RFC 3339.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct Interval {
    pub started_at: String,
    pub ended_at: String,
}

fn utc(value: &str) -> SensorResult<DateTime<FixedOffset>> {
    DateTime::parse_from_rfc3339(value)
        .ok()
        .filter(|time| time.offset().local_minus_utc() == 0)
        .ok_or_else(|| invalid("Measurement time must be RFC 3339 UTC"))
}

impl Interval {
    pub fn check(&self) -> SensorResult<()> {
        if utc(&self.ended_at)? < utc(&self.started_at)? {
            return Err(invalid("Measurement interval ends before it starts"));
        }
        Ok(())
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Quality {
    Good,
    Degraded,
    Invalid,
}

/// Original reading of one scalar channel, before any derivation.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct ScalarReading {
    pub channel: String,
    pub value: f64,
    pub unit: String,
    pub interval: Interval,
    pub quality: Quality,
}

#[derive(Clone, Debug, PartialEq)]
#[non_exhaustive]
pub enum Sample {
    /// Canonical sweep fields: `frequencies_hz`, `levels`, `level_unit`,
    /// `interval` and `settings`. The host assigns identifiers.
    Spectrum(Value),
    /// Canonical receiver observation fields. The host assigns identifiers.
    Observation(Value),
    Scalar(Vec<ScalarReading>),
}

impl Sample {
    /// Reject output that contradicts the declared channels or units.
    pub fn check(&self, descriptor: &DriverDescriptor) -> SensorResult<()> {
        let radio = |kind: ChannelKind, body: &Value, extra: &str| -> SensorResult<()> {
            if !descriptor.channels.iter().any(|c| c.kind == kind) {
                return Err(invalid("Sample kind is not declared by the driver"));
            }
            if body["level_unit"].as_str() != Some(descriptor.unit.as_str()) {
                return Err(invalid("Sample unit differs from the declared unit"));
            }
            if !body[extra].is_object() {
                return Err(invalid(format!("Sample {extra} must be an object")));
            }
            serde_json::from_value::<Interval>(body["interval"].clone())
                .map_err(|_| invalid("Sample interval is required"))?
                .check()
        };
        match self {
            Self::Spectrum(body) => {
                radio(ChannelKind::Spectrum, body, "settings")?;
                let grid = body["frequencies_hz"].as_array();
                let levels = body["levels"].as_array();
                match (grid, levels) {
                    (Some(grid), Some(levels))
                        if !grid.is_empty()
                            && grid.len() == levels.len()
                            && grid.iter().all(Value::is_u64)
                            && levels
                                .iter()
                                .all(|v| v.as_f64().is_some_and(f64::is_finite)) =>
                    {
                        Ok(())
                    }
                    _ => Err(invalid("Spectrum needs matching integer Hz and levels")),
                }
            }
            Self::Observation(body) => {
                radio(ChannelKind::ReceiverObservation, body, "metadata")?;
                if !body["frequency_hz"].is_u64()
                    || !body["level"].as_f64().is_some_and(f64::is_finite)
                {
                    return Err(invalid("Observation needs integer Hz and a level"));
                }
                Ok(())
            }
            Self::Scalar(readings) => {
                if readings.is_empty() {
                    return Err(invalid("Scalar sample has no readings"));
                }
                let mut seen = BTreeSet::new();
                for reading in readings {
                    let channel = descriptor
                        .channel(&reading.channel)
                        .filter(|c| c.kind == ChannelKind::Scalar)
                        .ok_or_else(|| invalid("Scalar channel is not declared"))?;
                    if !seen.insert(channel.id.as_str()) {
                        return Err(invalid("Duplicate scalar channel in one sample"));
                    }
                    if reading.unit != channel.unit {
                        return Err(invalid("Sample unit differs from the declared unit"));
                    }
                    if !reading.value.is_finite() {
                        return Err(invalid("Scalar value must be finite"));
                    }
                    reading.interval.check()?;
                }
                Ok(())
            }
        }
    }
}
