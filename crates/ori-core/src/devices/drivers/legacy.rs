//! Wrappers that run the existing adapters through the driver contract
//! without changing their validation, ordering or output.
use super::*;

pub(super) const IDS: [&str; 5] = [
    "tinysa-sim",
    "ardv1-sim",
    "tinysa-serial",
    "ardv1-serial",
    rf_explorer::ADAPTER,
];

struct Legacy(DriverDescriptor);

pub(super) fn registry() -> Drivers {
    let mut drivers = Drivers::new();
    for descriptor in catalog::legacy() {
        drivers
            .register(Legacy(descriptor))
            .expect("valid built-in driver");
    }
    drivers
}

impl Driver<CoreHost> for Legacy {
    fn descriptor(&self) -> &DriverDescriptor {
        &self.0
    }
    fn validate(&self, stream: &DeviceStream) -> DeviceResult<()> {
        if self.0.simulated {
            simulator::Simulated::new(stream).map(drop)
        } else {
            Profile::read(stream)?;
            transport::baud(&stream.settings.clone().unwrap_or_default()).map(drop)
        }
    }
    fn open<'a>(&'a self, context: Open<'a>) -> DeviceFuture<'a, Adapter> {
        Box::pin(async move {
            let Open {
                stream,
                settings,
                options,
                serial,
                output,
            } = context;
            let Some(Serial {
                transport,
                factory,
                profile,
                gate,
                zs407_plan,
                survey,
                grid,
                receiver_run,
            }) = serial
            else {
                let simulator = simulator::Simulated::new(stream)?;
                return Ok(Box::new(Simulated(simulator)) as Adapter);
            };
            let (priority, required) = survey.unwrap_or((None, 0));
            let native = match profile.ok_or(DeviceError::Closed)? {
                Profile::RfExplorer(plan) => {
                    let usb = factory.usb_identity(stream);
                    if let Some(expected) = settings.get("expected_usb_identity")
                        && (expected.as_str().is_none() || expected.as_str() != usb.as_deref())
                    {
                        return Err(DeviceError::Invalid(
                            "RF Explorer differs at expected_usb_identity".into(),
                        ));
                    }
                    Native::RfExplorer(Arc::new(rf_explorer::Connection::new(
                        transport,
                        plan,
                        options.io_limits.clone(),
                        usb,
                    )?))
                }
                Profile::Analyzer(config) => Native::Analyzer(TinySaActor::spawn(
                    if let Some(plan) = zs407_plan {
                        TinySa::new_zs407_survey(
                            transport,
                            plan.start_hz,
                            plan.stop_hz,
                            plan.step_hz,
                            plan.rbw_hz,
                            plan.ultra,
                            options.io_limits.clone(),
                        )?
                        .with_survey_priority(priority, required)?
                    } else if zs407_rx(stream) {
                        TinySa::new_zs407_receive(transport, config, options.io_limits.clone())?
                    } else if let Some(wide) = grid {
                        TinySa::new_for_grid(transport, config, options.io_limits.clone(), wide)?
                    } else {
                        TinySa::new(transport, config, options.io_limits.clone())?
                    },
                    1,
                )?),
                Profile::Receiver(config, scope, readback) => {
                    let mut adapter = ArDv1::new(transport, config, options.io_limits.clone())?;
                    if let Some(window) = &gate.acquisition_window {
                        adapter = adapter.with_acquisition_window(window.clone());
                    }
                    adapter =
                        match scope {
                            Some(Scope::Once(scope)) => {
                                output.scope_points = Some(scope.points());
                                adapter.with_scope(scope)?
                            }
                            Some(Scope::Cyclic(plan)) => {
                                let run = receiver_run.ok_or(DeviceError::Closed)?;
                                adapter.with_cyclic_stream(plan, move |serial| {
                                    run.confirm(serial).map_err(|_| {
                                        ori_instruments::InstrumentError::UnsupportedProfile(
                                    "AR-DV1 run binding did not verify; start a new session".into())
                                    })
                                })?
                            }
                            None if readback => adapter.with_frequency_readback()?,
                            None => adapter,
                        };
                    Native::Receiver(ArDv1Actor::spawn(adapter, 1)?)
                }
            };
            output.native = Some(native.clone());
            Ok(wrap(native))
        })
    }
}

pub(in crate::devices) fn wrap(native: Native) -> Adapter {
    match native {
        Native::Analyzer(actor) => Box::new(Analyzer(actor)),
        Native::Receiver(actor) => Box::new(Receiver(actor)),
        Native::RfExplorer(connection) => Box::new(RfExplorer(connection)),
    }
}

struct Simulated(simulator::Simulated);
impl DriverInstance<CoreHost> for Simulated {
    fn prepare<'a>(&'a mut self, Prepare { worker, .. }: Prepare<'a>) -> DeviceFuture<'a, ()> {
        Box::pin(async move {
            let simulator = &self.0;
            worker
                .status
                .lock()
                .map_err(|_| DeviceError::Closed)?
                .current = simulator.details();
            Ok(())
        })
    }
    fn poll<'a>(&'a mut self, Poll { worker, window, .. }: Poll<'a>) -> DeviceFuture<'a, Value> {
        Box::pin(async move {
            let simulator = &mut self.0;
            if let Some(window) = window {
                simulator.select_window(window)?;
            }
            simulator.poll(&worker.stream)
        })
    }
    fn tune<'a>(
        &'a mut self,
        Tune {
            worker,
            frequency,
            mode,
            stage,
            ..
        }: Tune<'a>,
    ) -> DeviceFuture<'a, Value> {
        Box::pin(async move {
            let simulator = &mut self.0;
            if !stage.begin_io() {
                return Err(DeviceError::Denied);
            }
            let tuned = simulator.tune(frequency, mode.as_deref())?;
            worker.applied_revision.fetch_add(1, Ordering::AcqRel);
            worker
                .status
                .lock()
                .map_err(|_| DeviceError::Closed)?
                .current = tuned.clone();
            Ok(tuned)
        })
    }
}

struct RfExplorer(Arc<rf_explorer::Connection>);
impl DriverInstance<CoreHost> for RfExplorer {
    fn prepare<'a>(&'a mut self, Prepare { worker, gate }: Prepare<'a>) -> DeviceFuture<'a, ()> {
        Box::pin(async move {
            let connection = &self.0;
            connection
                .prepare(worker.actor_gate(gate.clone(), false, None))
                .await
        })
    }
    fn poll<'a>(&'a mut self, Poll { worker, .. }: Poll<'a>) -> DeviceFuture<'a, Value> {
        Box::pin(async move {
            let connection = &self.0;
            let owner = worker.clone();
            let check = Arc::new(move || {
                // Graceful stop permits the current frame to finish. A force
                // stop cancels the read and prevents later publication.
                if owner.draining_poll() || owner.live().is_ok() {
                    Ok(())
                } else {
                    Err(ori_instruments::InstrumentError::PolicyDenied)
                }
            });
            connection
                .poll(&worker.stream, &worker.instance, worker.period, check)
                .await
        })
    }
    fn tune<'a>(&'a mut self, _: Tune<'a>) -> DeviceFuture<'a, Value> {
        tune_unsupported()
    }
    fn close(self: Box<Self>) -> DeviceFuture<'static, ()> {
        Box::pin(async move { Native::RfExplorer(self.0).close().await })
    }
}

struct Analyzer(TinySaActor);
impl DriverInstance<CoreHost> for Analyzer {
    fn prepare<'a>(&'a mut self, Prepare { worker, gate }: Prepare<'a>) -> DeviceFuture<'a, ()> {
        Box::pin(async move {
            let actor = &self.0;
            let request = actor.enqueue_checked(
                TinySaRequest::Prepare,
                worker.actor_gate(gate.clone(), false, None),
            )?;
            if !matches!(request.result().await?, TinySaReply::Ready) {
                return Err(DeviceError::Worker("Unexpected safe-prepare reply".into()));
            }
            if worker
                .stream
                .settings
                .as_ref()
                .and_then(|settings| settings.get("monitoring_instrument_context"))
                .is_some_and(|value| value == "inspect")
            {
                let inspection = actor
                    .enqueue_checked(
                        TinySaRequest::Inspect,
                        worker.actor_gate(gate.clone(), false, None),
                    )?
                    .result()
                    .await?;
                if !matches!(inspection, TinySaReply::Inspection(_)) {
                    return Err(DeviceError::Worker("Unexpected inspect reply".into()));
                }
            }
            let state = actor.state();
            if !state.profile_verified
                || state.restart_required
                || state.closed
                || state.device_mode != ori_instruments::DeviceMode::Input
                || state.settings_source != "command_acknowledged"
            {
                return Err(DeviceError::Worker(
                    "Safe prepare did not confirm input mode".into(),
                ));
            }
            *worker.preparation.lock().map_err(|_| DeviceError::Closed)? = Some(PrepareReport {
                profile: if zs407_rx(&worker.stream) {
                    ori_instruments::ZS407_RECEIVE_PROFILE
                } else {
                    ori_instruments::RECEIVE_PROFILE
                }
                .into(),
                acknowledged_at: crate::utc_now(),
                input_mode_acknowledged: true,
                generator_off_acknowledged: true,
                device_mode_readback: false,
                generator_output_readback: false,
                hardware_validation: "not_run".into(),
            });
            Ok(())
        })
    }
    fn poll<'a>(
        &'a mut self,
        Poll {
            worker,
            window,
            guard,
            ..
        }: Poll<'a>,
    ) -> DeviceFuture<'a, Value> {
        Box::pin(async move {
            let actor = &self.0;
            let owner = worker.clone();
            match actor
                .enqueue_guarded(
                    window
                        .map(|window| {
                            let config = ReceiveConfig {
                                start_hz: window.start_hz,
                                stop_hz: window.stop_hz,
                                points: window.points,
                                rbw_hz: window.rbw_hz,
                            };
                            if window.step_hz.is_some() {
                                TinySaRequest::PollGrid(config)
                            } else {
                                TinySaRequest::PollBand(config)
                            }
                        })
                        .unwrap_or(TinySaRequest::Poll),
                    move || {
                        owner
                            .live()
                            .map_err(|_| ori_instruments::InstrumentError::PolicyDenied)
                    },
                )?
                .result()
                .await?
            {
                TinySaReply::Spectrum(sample) => {
                    if sample.kind != ori_instruments::SpectrumKind::RawSpectrum
                        || sample.level_unit != "dBm"
                    {
                        return Err(DeviceError::NonRawMonitoring(Box::new(sample)));
                    }
                    let mut result = value(&sample)?;
                    let state = actor.state();
                    let context = state.control_profile_verified.then(|| {
                        ori_instruments::TinySaProvenanceContext {
                            connection_id: worker.instance.clone(),
                            revision: worker.control.revision(),
                        }
                    });
                    let mut settings = ori_instruments::legacy_monitoring_settings(
                        &sample,
                        &state,
                        context.as_ref(),
                    )?;
                    if window.is_some_and(|w| w.step_hz.is_some()) {
                        settings["scan_ultra_input"] = state.settings["ultra"].clone();
                        settings["scan_ultra_source"] = json!("command_acknowledged");
                    }
                    if let Some(guard) = guard {
                        guard.prepare(&result, &mut settings)?;
                        guard.follow_up(worker, actor, &sample, &mut settings).await;
                    }
                    let object = result.as_object_mut().expect("spectrum object");
                    object.insert("settings".into(), settings);
                    object.remove("kind");
                    object.insert("id".into(), crate::new_id().into());
                    object.insert("session_id".into(), worker.stream.session_id.clone().into());
                    object.insert("stream_id".into(), worker.stream.id.clone().into());
                    Ok(result)
                }
                _ => Err(DeviceError::Worker("Unexpected spectrum reply".into())),
            }
        })
    }
    fn tune<'a>(&'a mut self, _: Tune<'a>) -> DeviceFuture<'a, Value> {
        tune_unsupported()
    }
    fn close(self: Box<Self>) -> DeviceFuture<'static, ()> {
        Box::pin(async move { Native::Analyzer(self.0).close().await })
    }
}

struct Receiver(ArDv1Actor);
impl DriverInstance<CoreHost> for Receiver {
    fn prepare<'a>(&'a mut self, Prepare { worker, gate }: Prepare<'a>) -> DeviceFuture<'a, ()> {
        Box::pin(async move {
            let actor = &self.0;
            let (config, scope) = match Profile::read(&worker.stream)? {
                Profile::Receiver(config, scope, _) => (config, scope),
                _ => unreachable!(),
            };
            if scope.is_some() {
                let reply = actor
                    .enqueue_checked(
                        ArDv1Request::Prepare,
                        worker.actor_gate(gate.clone(), false, None),
                    )?
                    .result()
                    .await?;
                if !matches!(reply, ArDv1Reply::Ready) {
                    return Err(DeviceError::Worker(
                        "Unexpected AR-DV1 scope prepare reply".into(),
                    ));
                }
                return Ok(());
            }
            let request = actor.enqueue_checked(
                ArDv1Request::Tune {
                    frequency_hz: config.frequency_hz,
                    mode: config.mode,
                },
                worker.actor_gate(gate.clone(), true, None),
            )?;
            request.result().await?;
            worker.confirmed_tunes.fetch_add(1, Ordering::AcqRel);
            Ok(())
        })
    }
    fn poll<'a>(
        &'a mut self,
        Poll {
            worker,
            cyclic_point,
            ..
        }: Poll<'a>,
    ) -> DeviceFuture<'a, Value> {
        Box::pin(async move {
            let actor = &self.0;
            let owner = worker.clone();
            match actor
                .enqueue_guarded(
                    cyclic_point.map_or(ArDv1Request::Poll, |point| {
                        ArDv1Request::PollCyclicPoint { index: point.index }
                    }),
                    move || {
                        owner
                            .live()
                            .map_err(|_| ori_instruments::InstrumentError::PolicyDenied)
                    },
                )?
                .result()
                .await?
            {
                ArDv1Reply::Observation(sample) => Ok(
                    json!({"id":crate::new_id(),"session_id":worker.stream.session_id,"stream_id":worker.stream.id,"interval":value(&sample.interval)?,"frequency_hz":sample.frequency_hz,"mode":sample.mode,"level":sample.level,"level_unit":sample.level_unit,"squelch_open":sample.squelch_open,"decoded_mode":sample.decoded_mode,"metadata":sample.metadata}),
                ),
                _ => Err(DeviceError::Worker("Unexpected receiver reply".into())),
            }
        })
    }
    fn tune<'a>(
        &'a mut self,
        Tune {
            worker,
            frequency,
            mode,
            gate,
            stage,
        }: Tune<'a>,
    ) -> DeviceFuture<'a, Value> {
        Box::pin(async move {
            let actor = &self.0;
            let mode = mode
                .as_deref()
                .filter(|v| !v.is_empty())
                .map(str::parse::<ReceiverMode>)
                .transpose()?
                .or(actor.state().mode)
                .unwrap_or(ReceiverMode::Fm);
            let request = actor.enqueue_checked(
                ArDv1Request::Tune {
                    frequency_hz: frequency,
                    mode,
                },
                worker.actor_gate(gate.clone(), true, Some(stage)),
            )?;
            request.result().await?;
            worker.confirmed_tunes.fetch_add(1, Ordering::AcqRel);
            Ok(worker.snapshot().current)
        })
    }
    fn close(self: Box<Self>) -> DeviceFuture<'static, ()> {
        Box::pin(async move { Native::Receiver(self.0).close().await })
    }
}
