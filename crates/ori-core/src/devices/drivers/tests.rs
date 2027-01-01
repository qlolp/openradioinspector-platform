use super::*;
use ori_sensors::{
    ChannelDescriptor, ChannelKind, DriverFuture, InstanceConfig, OpenContext, PollContext, Sample,
    SettingDescriptor, Standalone, TuneRequest, Validation,
};

struct Factory;
impl TransportFactory for Factory {
    fn identity(&self, stream: &DeviceStream) -> DeviceResult<String> {
        // Two spellings of one port resolve to the same identity.
        let port = stream.port.as_deref().unwrap_or_default();
        Ok(port.trim_end_matches("-alias").to_owned())
    }
    fn open<'a>(&'a self, _: &'a DeviceStream) -> DeviceFuture<'a, BoxTransport> {
        Box::pin(async { Ok(Box::new(tokio::io::duplex(64).0) as BoxTransport) })
    }
}

struct Fake {
    descriptor: DriverDescriptor,
    closed: Arc<AtomicU64>,
}
struct Running {
    role: DriverRole,
    fail: bool,
    frequency: u64,
    closed: Arc<AtomicU64>,
    _transport: Option<ori_sensors::BoxTransport>,
}

impl Driver<Standalone> for Fake {
    fn descriptor(&self) -> &DriverDescriptor {
        &self.descriptor
    }
    fn validate(&self, config: &InstanceConfig) -> ori_sensors::SensorResult<()> {
        ori_sensors::check_config(&self.descriptor, config)
    }
    fn open<'a>(
        &'a self,
        context: OpenContext,
    ) -> DriverFuture<'a, Box<dyn DriverInstance<Standalone>>> {
        Box::pin(async move {
            Ok(Box::new(Running {
                role: self.descriptor.role,
                fail: context.config.settings.get("fail") == Some(&json!(1)),
                frequency: 100_000_000,
                closed: self.closed.clone(),
                _transport: context.transport,
            }) as Box<dyn DriverInstance<Standalone>>)
        })
    }
}

impl DriverInstance<Standalone> for Running {
    fn poll<'a>(&'a mut self, context: PollContext) -> DriverFuture<'a, Sample> {
        Box::pin(async move {
            (context.check)()?;
            if self.fail {
                return Err(SensorError::Failed("synthetic failure".into()));
            }
            let now = crate::utc_now();
            let interval = json!({"started_at": now, "ended_at": now});
            Ok(if self.role == DriverRole::Sensor {
                Sample::Scalar(vec![ori_sensors::ScalarReading {
                    channel: "main".into(),
                    value: 21.5,
                    unit: "Cel".into(),
                    interval: ori_sensors::Interval {
                        started_at: now.clone(),
                        ended_at: now,
                    },
                    quality: ori_sensors::Quality::Good,
                }])
            } else if self.role == DriverRole::SpectrumAnalyzer {
                Sample::Spectrum(json!({"id":"forged","stream_id":"forged",
                    "frequencies_hz":[100_000_000, 101_000_000, 102_000_000],
                    "levels":[-90.0,-60.0,-90.0],"level_unit":"dBm","interval":interval,
                    "settings":{"adapter":"tinysa-serial","simulated":false}}))
            } else {
                Sample::Observation(json!({"frequency_hz":self.frequency,"mode":"FM",
                    "level":12,"level_unit":"s_meter_count","interval":interval,
                    "squelch_open":true,"decoded_mode":null,"metadata":{}}))
            })
        })
    }
    fn tune<'a>(&'a mut self, request: TuneRequest) -> DriverFuture<'a, Value> {
        Box::pin(async move {
            (request.check)()?;
            self.frequency = request.frequency_hz;
            Ok(self.status())
        })
    }
    fn status(&self) -> Value {
        json!({"frequency_hz": self.frequency, "mode": "FM"})
    }
    fn close(self: Box<Self>) -> DriverFuture<'static, ()> {
        Box::pin(async move {
            self.closed.fetch_add(1, Ordering::AcqRel);
            Ok(())
        })
    }
}

fn fake(id: &str, role: DriverRole, connection: Connection, closed: &Arc<AtomicU64>) -> Fake {
    let (kind, unit) = match role {
        DriverRole::SpectrumAnalyzer => (ChannelKind::Spectrum, "dBm"),
        DriverRole::Receiver => (ChannelKind::ReceiverObservation, "s_meter_count"),
        DriverRole::Sensor => (ChannelKind::Scalar, "Cel"),
    };
    let mut descriptor = DriverDescriptor::new(id, id, role, unit);
    descriptor.channels = vec![ChannelDescriptor::new("main", "Main", kind, unit)];
    descriptor.settings = vec![SettingDescriptor::integer("fail", "Fail", 0, 1)];
    if connection == Connection::Internal {
        descriptor.simulated = true;
        descriptor.validation = Validation::Synthetic;
    }
    descriptor.connection = connection;
    if role == DriverRole::Receiver {
        descriptor.capabilities = vec!["tune".into()];
    }
    Fake {
        descriptor,
        closed: closed.clone(),
    }
}

fn stream(id: &str, role: &str, unit: &str, settings: Value) -> Value {
    json!({"id":id,"session_id":"s","device":id,"role":role,"state":"disconnected",
        "level_unit":unit,"settings":settings})
}

fn session(streams: Vec<Value>) -> Value {
    json!({"id":"s","name":"Drivers","state":"running","created_at":"2026-11-11T00:00:00.000000Z",
        "started_at":"2026-11-11T00:00:00.000000Z","ended_at":null,"contract_version":1,
        "metadata":{},"streams":streams})
}

async fn manager(
    dir: &tempfile::TempDir,
    streams: Vec<Value>,
    mode: crate::CoreMode,
    serial: bool,
    extra: Vec<Fake>,
) -> Arc<DeviceManager> {
    let archive =
        Archive::open(ori_archive::ArchiveConfig::new(dir.path().join("a.sqlite"))).unwrap();
    archive.create_session(session(streams)).await.unwrap();
    let options = DeviceOptions {
        transport: serial.then(|| Arc::new(Factory) as Arc<dyn TransportFactory>),
        ..DeviceOptions::default()
    };
    let mut manager = DeviceManager::new(archive, options, mode, dir.path().into());
    let owned = Arc::get_mut(&mut manager).unwrap();
    for driver in extra {
        standalone::register(&mut owned.drivers, Arc::new(driver)).unwrap();
    }
    manager
}

fn gate() -> ExecutionGate {
    ExecutionGate::new(|| Ok(()), None)
}

async fn until(
    manager: &DeviceManager,
    id: &str,
    done: impl Fn(&WorkerStatus) -> bool,
) -> WorkerStatus {
    tokio::time::timeout(Duration::from_secs(10), async {
        loop {
            let status = manager
                .list(Some("s"))
                .await
                .unwrap()
                .into_iter()
                .find(|w| w.stream_id == id)
                .unwrap();
            if done(&status) {
                return status;
            }
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
    })
    .await
    .expect("worker reached the expected state")
}

#[test]
fn builtin_defaults_pass_the_original_parsers() {
    let ids: Vec<_> = builtin()
        .drivers()
        .map(|d| d.descriptor().id.as_str())
        .collect();
    assert_eq!(ids[..legacy::IDS.len()], legacy::IDS);
    assert_eq!(ids[legacy::IDS.len()..], [ori_sensors::SCALAR_SIMULATOR_ID]);
    for driver in builtin().drivers() {
        let d = driver.descriptor();
        let mut settings = json!({"adapter": d.id});
        for setting in &d.settings {
            if let Some(default) = &setting.default {
                settings[&setting.key] = default.clone();
            }
        }
        let role = serde_json::to_value(d.role).unwrap();
        let mut raw = stream("x", role.as_str().unwrap(), &d.unit, settings);
        raw["port"] = json!("/dev/ttyFAKE0");
        if d.role == DriverRole::Sensor {
            raw["role"] = json!("receiver");
        }
        let mut parsed: DeviceStream = serde_json::from_value(raw).unwrap();
        if d.role == DriverRole::Sensor {
            parsed.role = DeviceRole::Sensor;
        }
        d.check_settings(parsed.settings.as_ref().unwrap()).unwrap();
        driver.validate(&parsed).unwrap();
    }
}

#[test]
fn declared_baud_rates_keep_previous_errors() {
    let read = |settings: Value| transport::baud(&serde_json::from_value(settings).unwrap());
    assert_eq!(read(json!({"adapter":"tinysa-serial"})).unwrap(), 9600);
    assert_eq!(read(json!({"adapter":"ardv1-serial"})).unwrap(), 115200);
    assert_eq!(read(json!({})).unwrap(), 115200);
    assert_eq!(
        read(json!({"adapter":rf_explorer::ADAPTER})).unwrap(),
        500_000
    );
    for (settings, message) in [
        (
            json!({"adapter":"tinysa-serial","baud":4800}),
            "baud должно быть в диапазоне 9600…115200",
        ),
        (
            json!({"adapter":"ardv1-serial","baud":10000}),
            "Unsupported native serial baud",
        ),
        (
            json!({"adapter":rf_explorer::ADAPTER,"baud":9600}),
            "baud должно быть в диапазоне 500000…500000",
        ),
    ] {
        assert_eq!(read(settings).unwrap_err().to_string(), message);
    }
}

#[tokio::test]
async fn catalog_reports_availability_for_the_node() {
    let one = || vec![stream("a", "receiver", "s_meter_count", json!({}))];
    for (mode, serial, tiny, rfe) in [
        (
            crate::CoreMode::Replay,
            false,
            json!("serial_disabled"),
            json!("live_serial_required"),
        ),
        (
            crate::CoreMode::Replay,
            true,
            Value::Null,
            json!("live_serial_required"),
        ),
        (crate::CoreMode::Live, true, Value::Null, Value::Null),
    ] {
        let dir = tempfile::tempdir().unwrap();
        let manager = manager(&dir, one(), mode, serial, vec![]).await;
        let catalog = manager.driver_catalog().unwrap();
        assert_eq!(catalog["max_instances"], 32);
        assert_eq!(catalog["drivers"][0]["available"], true);
        assert_eq!(catalog["drivers"][2]["unavailable_reason"], tiny);
        assert_eq!(catalog["drivers"][4]["unavailable_reason"], rfe);
    }
}

#[tokio::test]
async fn standalone_drivers_run_beside_legacy_adapters_and_fail_alone() {
    let dir = tempfile::tempdir().unwrap();
    let closed = Arc::new(AtomicU64::new(0));
    let mut wired = stream(
        "wired",
        "spectrum_analyzer",
        "dBm",
        json!({"adapter":"fake-serial","period_s":0.01,"baud":9600}),
    );
    wired["port"] = json!("fake-port");
    let mut twin = wired.clone();
    twin["id"] = json!("twin");
    twin["port"] = json!("fake-port-alias");
    let streams = vec![
        stream(
            "legacy",
            "spectrum_analyzer",
            "dBm",
            json!({"adapter":"tinysa-sim","period_s":0.01}),
        ),
        stream(
            "new",
            "spectrum_analyzer",
            "dBm",
            json!({"adapter":"fake-sim","period_s":0.01}),
        ),
        stream(
            "broken",
            "spectrum_analyzer",
            "dBm",
            json!({"adapter":"fake-sim","period_s":0.01,"fail":1,"max_consecutive_errors":1}),
        ),
        stream(
            "rx",
            "receiver",
            "s_meter_count",
            json!({"adapter":"fake-rx","period_s":0.01}),
        ),
        wired,
        twin,
    ];
    let manager = manager(
        &dir,
        streams,
        crate::CoreMode::Live,
        true,
        vec![
            fake(
                "fake-sim",
                DriverRole::SpectrumAnalyzer,
                Connection::Internal,
                &closed,
            ),
            fake(
                "fake-rx",
                DriverRole::Receiver,
                Connection::Internal,
                &closed,
            ),
            fake(
                "fake-serial",
                DriverRole::SpectrumAnalyzer,
                Connection::serial(9600, &[9600]),
                &closed,
            ),
        ],
    )
    .await;
    let session = manager.session("s").await.unwrap();
    assert!(manager.validate_guard_profiles(&session).is_err());

    let started = manager.start_session("s").await.unwrap();
    assert_eq!(started[5].state, "error");
    until(&manager, "broken", |w| !w.alive && w.state == "error").await;
    let new = until(&manager, "new", |w| w.measurements > 0).await;
    assert_eq!(new.current["simulated"], true);
    let sweep = manager
        .archive
        .get_sweep(new.last_measurement_id.as_deref().unwrap())
        .await
        .unwrap()
        .unwrap();
    assert_eq!(sweep["stream_id"], "new");
    assert_eq!(sweep["settings"]["adapter"], "fake-sim");
    assert_eq!(sweep["settings"]["simulated"], true);
    assert_eq!(
        sweep["settings"]["measurement_qualification"]["status"],
        "unverified"
    );
    until(&manager, "legacy", |w| w.measurements > 2).await;
    until(&manager, "wired", |w| w.measurements > 0).await;
    let rx = until(&manager, "rx", |w| w.measurements > 0).await;
    let observation = manager
        .archive
        .get_observation(rx.last_measurement_id.as_deref().unwrap())
        .await
        .unwrap()
        .unwrap();
    assert_eq!(observation["metadata"]["adapter"], "fake-rx");
    let tuned = manager
        .tune(Target::new("s", "rx"), 145_000_000, None, gate())
        .await
        .unwrap();
    assert_eq!(tuned.tuned["frequency_hz"], 145_000_000);
    tuned.revalidate().unwrap();
    manager.close().await.unwrap();
    assert_eq!(closed.load(Ordering::Acquire), 4);
}

#[tokio::test]
async fn oversized_and_unavailable_drivers_are_refused() {
    let closed = Arc::new(AtomicU64::new(0));
    let mut drivers = builtin().clone();
    let mut scalar = fake("scalar", DriverRole::Sensor, Connection::Internal, &closed);
    scalar.descriptor.channels[0].unit = "u".repeat(65);
    assert!(standalone::register(&mut drivers, Arc::new(scalar)).is_err());

    let dir = tempfile::tempdir().unwrap();
    let mut net = stream("n", "spectrum_analyzer", "dBm", json!({"adapter":"net"}));
    net["port"] = json!("127.0.0.1:1234");
    let manager = manager(
        &dir,
        vec![net],
        crate::CoreMode::Replay,
        false,
        vec![fake(
            "net",
            DriverRole::SpectrumAnalyzer,
            Connection::Network,
            &closed,
        )],
    )
    .await;
    assert!(matches!(
        manager.start_stream("s", "n", gate()).await,
        Err(DeviceError::Unsupported(_))
    ));
}

#[tokio::test]
async fn scalar_sensors_commit_independently_beside_radio_streams() {
    let dir = tempfile::tempdir().unwrap();
    let closed = Arc::new(AtomicU64::new(0));
    let streams = vec![stream(
        "radio",
        "spectrum_analyzer",
        "dBm",
        json!({"adapter":"tinysa-sim","period_s":0.01}),
    )];
    let mut probe = fake("probe", DriverRole::Sensor, Connection::Internal, &closed);
    probe.descriptor.simulated = false;
    probe.descriptor.validation = Validation::NotRun;
    let manager = manager(&dir, streams, crate::CoreMode::Replay, false, vec![probe]).await;
    for bad in [
        json!({"session_id":"s","adapter":"tinysa-sim"}),
        json!({"session_id":"s","adapter":"probe","settings":{"fail":7}}),
        json!({"session_id":"s","adapter":"probe","settings":{"adapter":"x"}}),
        json!({"session_id":"s","adapter":"probe","simulated":true}),
    ] {
        assert!(manager.sensor_record(bad).is_err());
    }
    let mut records = Vec::new();
    for (adapter, settings) in [
        ("scalar-sim", json!({"period_s":0.01})),
        ("probe", json!({"period_s":0.01})),
        (
            "probe",
            json!({"period_s":0.01,"fail":1,"max_consecutive_errors":1}),
        ),
    ] {
        let record = manager
            .sensor_record(json!({"session_id":"s","adapter":adapter,"settings":settings}))
            .unwrap();
        records.push(manager.archive.create_sensor_stream(record).await.unwrap());
    }
    let id = |i: usize| records[i]["id"].as_str().unwrap().to_owned();
    let wait = |i: usize, done: fn(&WorkerStatus) -> bool| {
        let (manager, record) = (manager.clone(), records[i].clone());
        async move {
            tokio::time::timeout(Duration::from_secs(10), async {
                loop {
                    let status = manager.sensor_worker(&record).unwrap();
                    if done(&status) {
                        return status;
                    }
                    tokio::time::sleep(Duration::from_millis(10)).await;
                }
            })
            .await
            .expect("sensor reached the expected state")
        }
    };
    assert_eq!(manager.start_session("s").await.unwrap().len(), 1);
    assert!(!manager.sensor_worker(&records[0]).unwrap().alive);
    for i in 0..3 {
        let _ = manager.start_stream("s", &id(i), gate()).await;
    }
    wait(2, |w| !w.alive && w.state == "error").await;
    let sim = wait(0, |w| w.measurements > 2).await;
    assert!(sim.last_measurement_id.is_some());
    wait(1, |w| w.measurements > 1).await;
    until(&manager, "radio", |w| w.measurements > 1).await;
    assert_eq!(manager.list(Some("s")).await.unwrap().len(), 1);
    let latest = manager.archive.latest_scalars("s", &id(0)).await.unwrap();
    assert_eq!(latest["items"].as_array().unwrap().len(), 3);
    assert_eq!(latest["items"][0]["adapter"], "scalar-sim");
    assert_eq!(latest["items"][0]["simulated"], true);
    assert_eq!(records[1]["simulated"], false);
    let own = manager.archive.latest_scalars("s", &id(1)).await.unwrap();
    assert_eq!(own["items"][0]["value"], 21.5);
    assert_eq!(own["items"][0]["simulated"], false);
    assert!(
        manager
            .tune(Target::new("s", &id(0)), 100_000_000, None, gate())
            .await
            .is_err()
    );
    assert_eq!(manager.stop_session("s").await.unwrap().len(), 1);
    assert!(!manager.sensor_worker(&records[0]).unwrap().alive);
    manager.close().await.unwrap();
}
