//! Adapts host-independent drivers to the core worker loop.
use super::*;
use ori_sensors::{
    Check, InstanceConfig, OpenContext, PollContext, Sample, Standalone, TuneRequest,
};

struct Bridge(Arc<dyn Driver<Standalone>>);
struct Instance {
    descriptor: DriverDescriptor,
    inner: Box<dyn DriverInstance<Standalone>>,
}

pub(super) fn register(
    drivers: &mut Drivers,
    driver: Arc<dyn Driver<Standalone>>,
) -> ori_sensors::SensorResult<()> {
    let descriptor = driver.descriptor();
    if descriptor.role == DriverRole::Sensor
        && (descriptor.channels.len() > ori_archive::SCALAR_BATCH_LIMIT
            || descriptor.channels.iter().any(|c| c.unit.len() > 64))
    {
        return Err(SensorError::Invalid(format!(
            "Driver {} exceeds scalar storage limits",
            descriptor.id
        )));
    }
    drivers.register(Bridge(driver))
}

pub(in crate::devices) fn is_sensor(stream: &DeviceStream) -> bool {
    stream.role == DeviceRole::Simulator
        && stream
            .capabilities
            .as_ref()
            .is_some_and(|c| c.iter().any(|c| c == ori_archive::SENSOR_STREAM_CAPABILITY))
}

fn config(stream: &DeviceStream, id: &str) -> DeviceResult<InstanceConfig> {
    let role = match stream.role {
        DeviceRole::SpectrumAnalyzer => DriverRole::SpectrumAnalyzer,
        DeviceRole::Receiver => DriverRole::Receiver,
        DeviceRole::Simulator if is_sensor(stream) => DriverRole::Sensor,
        DeviceRole::Simulator => {
            return Err(DeviceError::Invalid(format!(
                "{id} does not accept the simulator role"
            )));
        }
    };
    Ok(InstanceConfig {
        instance_id: stream.id.clone(),
        driver_id: id.into(),
        role,
        unit: stream.level_unit.clone(),
        endpoint: stream.port.clone(),
        settings: stream.settings.clone().unwrap_or_default(),
    })
}

impl Driver<CoreHost> for Bridge {
    fn descriptor(&self) -> &DriverDescriptor {
        self.0.descriptor()
    }
    fn validate(&self, stream: &DeviceStream) -> DeviceResult<()> {
        let descriptor = self.0.descriptor();
        let config = config(stream, &descriptor.id)?;
        // The host relies on these invariants even if a driver overrides validation.
        if config.role != descriptor.role || config.unit != descriptor.unit {
            return Err(DeviceError::Invalid(format!(
                "{} requires its declared role and unit {}",
                descriptor.id, descriptor.unit
            )));
        }
        if descriptor.connection.requires_endpoint()
            && config
                .endpoint
                .as_deref()
                .is_none_or(|e| e.trim().is_empty() || e.len() > 1000 || e.contains('\0'))
        {
            return Err(DeviceError::Invalid(format!(
                "{} requires an endpoint",
                descriptor.id
            )));
        }
        if let Some(baud) = baud(descriptor, &config.settings) {
            baud?;
        }
        Ok(self.0.validate(&config)?)
    }
    fn open<'a>(&'a self, context: Open<'a>) -> DeviceFuture<'a, Adapter> {
        Box::pin(async move {
            let descriptor = self.0.descriptor().clone();
            let inner = self
                .0
                .open(OpenContext {
                    config: config(context.stream, &descriptor.id)?,
                    transport: context
                        .serial
                        .map(|serial| Box::new(serial.transport) as ori_sensors::BoxTransport),
                })
                .await?;
            Ok(Box::new(Instance { descriptor, inner }) as Adapter)
        })
    }
}

impl Instance {
    fn publish(&self, worker: &Worker) -> DeviceResult<()> {
        let mut status = self.inner.status();
        if !status.is_object() {
            status = json!({});
        }
        status["simulated"] = json!(self.descriptor.simulated);
        status["hardware_validation"] = value(&self.descriptor.validation)?;
        worker
            .status
            .lock()
            .map_err(|_| DeviceError::Closed)?
            .current = status;
        Ok(())
    }
}

impl DriverInstance<CoreHost> for Instance {
    fn prepare<'a>(&'a mut self, Prepare { worker, gate }: Prepare<'a>) -> DeviceFuture<'a, ()> {
        Box::pin(async move {
            let (owner, gate) = (worker.clone(), gate.clone());
            let check: Check = Arc::new(move || {
                owner
                    .live()
                    .and_then(|()| gate.check(Some(&owner)))
                    .map_err(|_| SensorError::Cancelled)
            });
            self.inner.prepare(check).await?;
            self.publish(worker)
        })
    }
    fn poll<'a>(&'a mut self, Poll { worker, window, .. }: Poll<'a>) -> DeviceFuture<'a, Value> {
        Box::pin(async move {
            let owner = worker.clone();
            let sample = self
                .inner
                .poll(PollContext {
                    period: worker.period,
                    window: window.map(|w| ori_sensors::ScanWindow {
                        start_hz: w.start_hz,
                        stop_hz: w.stop_hz,
                        points: w.points,
                        rbw_hz: w.rbw_hz,
                    }),
                    check: Arc::new(move || {
                        if owner.draining_poll() || owner.live().is_ok() {
                            Ok(())
                        } else {
                            Err(SensorError::Cancelled)
                        }
                    }),
                })
                .await?;
            sample.check(&self.descriptor)?;
            let (mut body, extra) = match sample {
                Sample::Spectrum(body) => (body, "settings"),
                Sample::Observation(body) => (body, "metadata"),
                Sample::Scalar(readings) => {
                    let mut items = Vec::with_capacity(readings.len());
                    for reading in &readings {
                        let mut item = value(reading)?;
                        item["id"] = json!(crate::new_id());
                        item["session_id"] = json!(worker.stream.session_id);
                        item["stream_id"] = json!(worker.stream.id);
                        item["adapter"] = json!(self.descriptor.id);
                        item["simulated"] = json!(self.descriptor.simulated);
                        items.push(item);
                    }
                    self.publish(worker)?;
                    return Ok(Value::Array(items));
                }
                _ => {
                    return Err(DeviceError::Unsupported(
                        "Sample kind is not supported by this core".into(),
                    ));
                }
            };
            body["id"] = json!(crate::new_id());
            body["session_id"] = json!(worker.stream.session_id);
            body["stream_id"] = json!(worker.stream.id);
            body[extra]["adapter"] = json!(self.descriptor.id);
            body[extra]["simulated"] = json!(self.descriptor.simulated);
            self.publish(worker)?;
            Ok(body)
        })
    }
    fn tune<'a>(&'a mut self, request: Tune<'a>) -> DeviceFuture<'a, Value> {
        if self.descriptor.role != DriverRole::Receiver || !self.descriptor.has_capability("tune") {
            return tune_unsupported();
        }
        Box::pin(async move {
            let Tune {
                worker,
                frequency,
                mode,
                gate,
                stage,
            } = request;
            if !stage.begin_io() {
                return Err(DeviceError::Denied);
            }
            worker.applied_revision.fetch_add(1, Ordering::AcqRel);
            let owner = worker.clone();
            let tuned = self
                .inner
                .tune(TuneRequest {
                    frequency_hz: frequency,
                    mode,
                    check: Arc::new(move || {
                        owner
                            .live()
                            .and_then(|()| gate.check(Some(&owner)))
                            .map_err(|_| SensorError::Cancelled)
                    }),
                })
                .await?;
            if !tuned.is_object() {
                return Err(DeviceError::Worker("Tune reply must be an object".into()));
            }
            self.publish(worker)?;
            Ok(tuned)
        })
    }
    fn close(self: Box<Self>) -> DeviceFuture<'static, ()> {
        Box::pin(async move { Ok(self.inner.close().await?) })
    }
}
