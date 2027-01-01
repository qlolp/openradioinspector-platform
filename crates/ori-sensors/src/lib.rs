//! Contract for pluggable instruments and sensors.
//!
//! A [`Driver`] is a stateless factory registered at build time. Each
//! configured stream opens its own [`DriverInstance`]; the host owns that
//! instance in a separate worker, so one failure does not stop the others.
//! Drivers never write to the archive: they return [`Sample`]s to the host.

mod combination;
mod descriptor;
mod driver;
mod registry;
mod sample;
mod settings;
mod simulator;

pub use combination::{Combination, Link};
pub use descriptor::{
    Availability, CatalogEntry, ChannelDescriptor, ChannelKind, Connection, DriverDescriptor,
    DriverRole, LinkDescriptor, SerialRates, Validation,
};
pub use driver::{
    BoxTransport, Check, Driver, DriverFuture, DriverInstance, Host, OpenContext, PollContext,
    ScanWindow, Standalone, Transport, TuneRequest, check_config,
};
pub use registry::Registry;
pub use sample::{Interval, Quality, Sample, ScalarReading};
pub use settings::{SettingDescriptor, SettingKind, Settings};
pub use simulator::{SCALAR_SIMULATOR_ID, ScalarSimulator};

use serde::{Deserialize, Serialize};

/// Upper bound on instances in one combination; matches the core worker limit.
pub const MAX_INSTANCES: usize = 32;

#[derive(Clone, Debug, PartialEq, Eq, thiserror::Error)]
pub enum SensorError {
    #[error("{0}")]
    Invalid(String),
    #[error("{0}")]
    Unsupported(String),
    #[error("{0}")]
    Failed(String),
    #[error("Sensor operation was cancelled")]
    Cancelled,
}
pub type SensorResult<T> = Result<T, SensorError>;

pub(crate) fn invalid(message: impl Into<String>) -> SensorError {
    SensorError::Invalid(message.into())
}

pub(crate) fn identifier(value: &str) -> bool {
    !value.is_empty()
        && value.len() <= 64
        && value
            .bytes()
            .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'-' || b == b'_')
}

/// One configured use of a driver. Several instances may share a driver.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct InstanceConfig {
    pub instance_id: String,
    pub driver_id: String,
    pub role: DriverRole,
    /// Primary stream unit. Scalar channels carry their own units.
    pub unit: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub endpoint: Option<String>,
    #[serde(default)]
    pub settings: Settings,
}
