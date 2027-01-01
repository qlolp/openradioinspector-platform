use crate::{DriverDescriptor, InstanceConfig, Sample, SensorError, SensorResult, invalid};
use serde_json::{Value, json};
use std::{future::Future, pin::Pin, sync::Arc, time::Duration};
use tokio::io::{AsyncRead, AsyncWrite};

pub type DriverFuture<'a, T, E = SensorError> =
    Pin<Box<dyn Future<Output = Result<T, E>> + Send + 'a>>;

/// Host-specific context and error types.
///
/// New drivers implement [`Driver<Standalone>`] and stay independent of the
/// core. A host with richer execution context implements [`Host`] itself and
/// adapts standalone drivers into the same registry.
pub trait Host: Send + Sync + 'static {
    type Error: From<SensorError> + Send + 'static;
    type Config<'a>: Send + Sync + Copy;
    type Open<'a>: Send;
    type Prepare<'a>: Send;
    type Poll<'a>: Send;
    type Tune<'a>: Send;
    type Output: Send;
}

/// Stateless factory for one kind of instrument or sensor.
pub trait Driver<H: Host = Standalone>: Send + Sync + 'static {
    fn descriptor(&self) -> &DriverDescriptor;

    /// Validate configuration without touching hardware.
    fn validate(&self, config: H::Config<'_>) -> Result<(), H::Error>;

    /// Create an independent instance for one stream.
    fn open<'a>(
        &'a self,
        context: H::Open<'a>,
    ) -> DriverFuture<'a, Box<dyn DriverInstance<H>>, H::Error>;
}

/// One running instance, owned by a single worker.
pub trait DriverInstance<H: Host = Standalone>: Send {
    /// Bring the device into a safe receiving state.
    fn prepare<'a>(&'a mut self, _context: H::Prepare<'a>) -> DriverFuture<'a, (), H::Error> {
        Box::pin(async { Ok(()) })
    }

    fn poll<'a>(&'a mut self, context: H::Poll<'a>) -> DriverFuture<'a, H::Output, H::Error>;

    /// Optional receiver tuning. Returns the acknowledged state.
    fn tune<'a>(&'a mut self, _context: H::Tune<'a>) -> DriverFuture<'a, Value, H::Error> {
        Box::pin(async { Err(SensorError::Unsupported("Tuning is not supported".into()).into()) })
    }

    /// Cached state published to clients. Must not perform I/O.
    fn status(&self) -> Value {
        json!({})
    }

    /// Release the device. Called once, also after a failed `prepare`.
    fn close(self: Box<Self>) -> DriverFuture<'static, (), H::Error> {
        Box::pin(async { Ok(()) })
    }
}

/// Default validation for standalone drivers: role, unit, endpoint, schema.
pub fn check_config(descriptor: &DriverDescriptor, config: &InstanceConfig) -> SensorResult<()> {
    if config.driver_id != descriptor.id {
        return Err(invalid("Configuration names another driver"));
    }
    if config.role != descriptor.role || config.unit != descriptor.unit {
        return Err(invalid(format!(
            "{} requires its declared role and unit {}",
            descriptor.id, descriptor.unit
        )));
    }
    let endpoint = config.endpoint.as_deref();
    if descriptor.connection.requires_endpoint()
        && endpoint.is_none_or(|e| e.trim().is_empty() || e.len() > 1024 || e.contains('\0'))
    {
        return Err(invalid(format!("{} requires an endpoint", descriptor.id)));
    }
    descriptor.check_settings(&config.settings)
}

pub trait Transport: AsyncRead + AsyncWrite + Unpin + Send + 'static {}
impl<T: AsyncRead + AsyncWrite + Unpin + Send + 'static> Transport for T {}
pub type BoxTransport = Box<dyn Transport>;

/// Call before each device effect; an error means the operation must stop.
pub type Check = Arc<dyn Fn() -> SensorResult<()> + Send + Sync>;

pub struct OpenContext {
    pub config: InstanceConfig,
    /// Present for [`crate::Connection::Serial`].
    pub transport: Option<BoxTransport>,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct ScanWindow {
    pub start_hz: u64,
    pub stop_hz: u64,
    pub points: u32,
    pub rbw_hz: u32,
}

#[derive(Clone)]
pub struct PollContext {
    pub period: Duration,
    pub window: Option<ScanWindow>,
    pub check: Check,
}

#[derive(Clone)]
pub struct TuneRequest {
    pub frequency_hz: u64,
    pub mode: Option<String>,
    pub check: Check,
}

/// Host-independent driver interface for new drivers.
pub struct Standalone;
impl Host for Standalone {
    type Error = SensorError;
    type Config<'a> = &'a InstanceConfig;
    type Open<'a> = OpenContext;
    type Prepare<'a> = Check;
    type Poll<'a> = PollContext;
    type Tune<'a> = TuneRequest;
    type Output = Sample;
}
