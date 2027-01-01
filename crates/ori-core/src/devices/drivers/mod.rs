//! Driver registry of the device manager. Existing adapters are wrapped in
//! `legacy`; new drivers implement `ori_sensors::Driver<Standalone>` and are
//! listed in `standalone_drivers`.
mod catalog;
mod legacy;
mod standalone;
#[cfg(test)]
mod tests;

#[cfg(test)]
pub(super) use legacy::wrap;

use super::*;
use ori_sensors::{
    Availability, Connection, Driver, DriverDescriptor, DriverInstance, DriverRole, Host,
    Registry as SensorRegistry, SensorError,
};
use std::sync::OnceLock;

pub(super) struct CoreHost;
pub(super) type Adapter = Box<dyn DriverInstance<CoreHost>>;
pub(super) type Drivers = SensorRegistry<CoreHost>;

impl Host for CoreHost {
    type Error = DeviceError;
    type Config<'a> = &'a DeviceStream;
    type Open<'a> = Open<'a>;
    type Prepare<'a> = Prepare<'a>;
    type Poll<'a> = Poll<'a>;
    type Tune<'a> = Tune<'a>;
    type Output = Value;
}

impl From<SensorError> for DeviceError {
    fn from(error: SensorError) -> Self {
        match error {
            SensorError::Invalid(message) => Self::Invalid(message),
            SensorError::Unsupported(message) => Self::Unsupported(message),
            SensorError::Failed(message) => Self::Worker(message),
            SensorError::Cancelled => Self::Cancelled,
        }
    }
}

pub(super) struct Open<'a> {
    pub stream: &'a DeviceStream,
    pub settings: &'a ori_contracts::JSONObject,
    pub options: &'a DeviceOptions,
    pub serial: Option<Serial>,
    pub output: &'a mut Opened,
}

pub(super) struct Serial {
    pub transport: transport::OwnedTransport,
    pub factory: Arc<dyn TransportFactory>,
    pub profile: Option<Profile>,
    pub gate: ExecutionGate,
    pub zs407_plan: Option<zs407::Plan>,
    pub survey: Option<(Option<u64>, u64)>,
    pub grid: Option<bool>,
    pub receiver_run: Option<ori_runtime::receiver_run::ReceiverRun>,
}

/// Side outputs of opening that the worker loop keeps.
#[derive(Default)]
pub(super) struct Opened {
    pub native: Option<Native>,
    pub scope_points: Option<usize>,
}

pub(super) struct Prepare<'a> {
    pub worker: &'a Arc<Worker>,
    pub gate: &'a ExecutionGate,
}

pub(super) struct Poll<'a> {
    pub worker: &'a Arc<Worker>,
    pub window: Option<ori_guard::ScanWindow>,
    pub cyclic_point: Option<cyclic_scan::Cursor>,
    pub guard: Option<&'a mut zs407::Guard>,
}

pub(super) struct Tune<'a> {
    pub worker: &'a Arc<Worker>,
    pub frequency: u64,
    pub mode: Option<String>,
    pub gate: ExecutionGate,
    pub stage: Arc<receipt::TuneStage>,
}

/// Build-time list of drivers written against the standalone interface.
fn standalone_drivers() -> Vec<Arc<dyn Driver<ori_sensors::Standalone>>> {
    vec![Arc::new(ori_sensors::ScalarSimulator::default())]
}

pub(super) fn builtin() -> &'static Drivers {
    static DRIVERS: OnceLock<Drivers> = OnceLock::new();
    DRIVERS.get_or_init(|| {
        let mut drivers = legacy::registry();
        for driver in standalone_drivers() {
            standalone::register(&mut drivers, driver).expect("valid built-in driver");
        }
        drivers
    })
}

pub(super) use standalone::is_sensor;

pub(super) fn is_legacy(id: &str) -> bool {
    legacy::IDS.contains(&id)
}

/// Resolve the serial line rate declared by a driver.
pub(super) fn baud(
    descriptor: &DriverDescriptor,
    settings: &ori_contracts::JSONObject,
) -> Option<DeviceResult<u32>> {
    let Connection::Serial(rates) = &descriptor.connection else {
        return None;
    };
    let low = rates.allowed_baud.iter().copied().min().unwrap_or(0);
    let high = rates.allowed_baud.iter().copied().max().unwrap_or(0);
    Some(
        simulator::integer(
            settings,
            "baud",
            rates.default_baud.into(),
            low.into(),
            high.into(),
        )
        .and_then(|baud| {
            let baud = baud as u32;
            if rates.allowed_baud.contains(&baud) {
                Ok(baud)
            } else {
                Err(DeviceError::Invalid(
                    "Unsupported native serial baud".into(),
                ))
            }
        }),
    )
}

fn availability(
    descriptor: &DriverDescriptor,
    mode: crate::CoreMode,
    serial: bool,
) -> Availability {
    if descriptor.id == rf_explorer::ADAPTER && !(serial && mode == crate::CoreMode::Live) {
        return Availability::unavailable("live_serial_required");
    }
    match descriptor.connection {
        Connection::Internal => Availability::ready(),
        Connection::Serial(_) if serial => Availability::ready(),
        Connection::Serial(_) => Availability::unavailable("serial_disabled"),
        Connection::Network if mode == crate::CoreMode::Live => Availability::ready(),
        Connection::Network => Availability::unavailable("live_mode_required"),
    }
}

impl DeviceManager {
    pub(super) fn driver(&self, id: &str) -> Option<&Arc<dyn Driver<CoreHost>>> {
        self.drivers.get(id)
    }

    pub(super) fn admit_standalone(&self, descriptor: &DriverDescriptor) -> DeviceResult<()> {
        if availability(descriptor, self.mode, self.options.transport.is_some()).available {
            Ok(())
        } else {
            Err(DeviceError::Unsupported(format!(
                "Driver {} is unavailable on this node",
                descriptor.id
            )))
        }
    }

    pub(crate) fn driver_catalog(&self) -> DeviceResult<Value> {
        let serial = self.options.transport.is_some();
        let drivers = self
            .drivers
            .catalog(|descriptor| availability(descriptor, self.mode, serial));
        Ok(json!({
            "schema_version": 1,
            "max_instances": self.options.max_workers,
            "drivers": value(&drivers)?,
        }))
    }
}

fn tune_unsupported<T: Send + 'static>() -> DeviceFuture<'static, T> {
    Box::pin(async {
        Err(DeviceError::Worker(
            "Перестройка доступна только потоку receiver".into(),
        ))
    })
}
