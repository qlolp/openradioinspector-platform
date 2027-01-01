use ori_sensors::*;
use serde_json::json;
use std::{sync::Arc, time::Duration};

struct Fake(DriverDescriptor);
struct Running {
    descriptor: DriverDescriptor,
    value: f64,
}

fn interval() -> Interval {
    Interval {
        started_at: "2026-01-01T00:00:00Z".into(),
        ended_at: "2026-01-01T00:00:01Z".into(),
    }
}

impl Driver<Standalone> for Fake {
    fn descriptor(&self) -> &DriverDescriptor {
        &self.0
    }
    fn validate(&self, config: &InstanceConfig) -> SensorResult<()> {
        check_config(&self.0, config)
    }
    fn open<'a>(
        &'a self,
        context: OpenContext,
    ) -> DriverFuture<'a, Box<dyn DriverInstance<Standalone>>> {
        Box::pin(async move {
            self.validate(&context.config)?;
            let value = context
                .config
                .settings
                .get("value")
                .and_then(|v| v.as_f64())
                .unwrap_or(20.0);
            Ok(Box::new(Running {
                descriptor: self.0.clone(),
                value,
            }) as Box<dyn DriverInstance<Standalone>>)
        })
    }
}

impl DriverInstance<Standalone> for Running {
    fn poll<'a>(&'a mut self, context: PollContext) -> DriverFuture<'a, Sample> {
        Box::pin(async move {
            (context.check)()?;
            if self.value < 0.0 {
                return Err(SensorError::Failed("synthetic failure".into()));
            }
            Ok(Sample::Scalar(
                self.descriptor
                    .channels
                    .iter()
                    .map(|c| ScalarReading {
                        channel: c.id.clone(),
                        value: self.value,
                        unit: c.unit.clone(),
                        interval: interval(),
                        quality: Quality::Good,
                    })
                    .collect(),
            ))
        })
    }
}

fn climate() -> DriverDescriptor {
    let mut d = DriverDescriptor::new("climate-sim", "Climate", DriverRole::Sensor, "mixed");
    d.simulated = true;
    d.validation = Validation::Synthetic;
    d.channels = vec![
        ChannelDescriptor::new("temperature", "Temperature", ChannelKind::Scalar, "Cel"),
        ChannelDescriptor::new("humidity", "Humidity", ChannelKind::Scalar, "%"),
    ];
    d.settings = vec![SettingDescriptor::number(
        "value",
        "Value",
        Some(-50.0),
        Some(100.0),
    )];
    d
}

fn analyzer() -> DriverDescriptor {
    let mut d = DriverDescriptor::new("analyzer", "Analyzer", DriverRole::SpectrumAnalyzer, "dBm");
    d.connection = Connection::serial(9600, &[9600]);
    d.channels = vec![ChannelDescriptor::new(
        "spectrum",
        "Spectrum",
        ChannelKind::Spectrum,
        "dBm",
    )];
    d.max_instances = Some(2);
    d.links = vec![LinkDescriptor {
        kind: "ambient".into(),
        title: "Ambient".into(),
        target_roles: vec![DriverRole::Sensor],
        max_links: 1,
    }];
    d
}

fn registry() -> Registry {
    let mut registry = Registry::new();
    registry.register(Fake(climate())).unwrap();
    registry.register(Fake(analyzer())).unwrap();
    registry
}

fn instance(id: &str, d: &DriverDescriptor, endpoint: Option<&str>) -> InstanceConfig {
    InstanceConfig {
        instance_id: id.into(),
        driver_id: d.id.clone(),
        role: d.role,
        unit: d.unit.clone(),
        endpoint: endpoint.map(Into::into),
        settings: Settings::new(),
    }
}

fn poll() -> PollContext {
    PollContext {
        period: Duration::ZERO,
        window: None,
        check: Arc::new(|| Ok(())),
    }
}

#[test]
fn registry_rejects_duplicates_and_inconsistent_descriptors() {
    let mut registry = registry();
    assert!(registry.register(Fake(climate())).is_err());
    assert!(matches!(
        registry.require("missing"),
        Err(SensorError::Unsupported(_))
    ));
    let mut bad = climate();
    bad.id = "other".into();
    bad.validation = Validation::Hardware;
    assert!(registry.register(Fake(bad)).is_err());
    let mut bad = climate();
    bad.id = "other".into();
    bad.channels[1].id = "temperature".into();
    assert!(registry.register(Fake(bad)).is_err());
    let mut bad = climate();
    bad.id = "other".into();
    bad.settings = vec![SettingDescriptor::integer("n", "N", 1, 5).default_value(9)];
    assert!(registry.register(Fake(bad)).is_err());
}

#[test]
fn catalog_round_trips_through_json() {
    let catalog = registry().catalog(|d| {
        if d.simulated {
            Availability::ready()
        } else {
            Availability::unavailable("serial_disabled")
        }
    });
    let value = serde_json::to_value(&catalog).unwrap();
    assert_eq!(value[0]["role"], "sensor");
    assert_eq!(value[0]["connection"], json!({"kind": "internal"}));
    assert_eq!(value[0]["settings"][0]["kind"], "number");
    assert_eq!(value[1]["connection"]["default_baud"], 9600);
    assert_eq!(value[1]["unavailable_reason"], "serial_disabled");
    let back: Vec<CatalogEntry> = serde_json::from_value(value).unwrap();
    assert_eq!(back, catalog);
}

#[test]
fn default_validation_enforces_role_unit_endpoint_and_schema() {
    let registry = registry();
    let mut config = instance("a", &climate(), None);
    registry.validate(&config.driver_id, &config).unwrap();
    config.settings.insert("value".into(), json!(500));
    assert!(registry.validate(&config.driver_id, &config).is_err());
    config.settings.clear();
    config.settings.insert("unknown".into(), json!(1));
    assert!(registry.validate(&config.driver_id, &config).is_err());
    config.settings.clear();
    config.unit = "dBm".into();
    assert!(registry.validate(&config.driver_id, &config).is_err());
    let missing = instance("b", &analyzer(), None);
    assert!(registry.validate(&missing.driver_id, &missing).is_err());
}

#[tokio::test]
async fn instances_of_one_driver_run_and_fail_independently() {
    let registry = registry();
    let driver = registry.require("climate-sim").unwrap();
    let mut good = instance("good", &climate(), None);
    good.settings.insert("value".into(), json!(21.5));
    let mut bad = instance("bad", &climate(), None);
    bad.settings.insert("value".into(), json!(-1));
    let open = |config| {
        driver.open(OpenContext {
            config,
            transport: None,
        })
    };
    let mut good = open(good).await.unwrap();
    let mut bad = open(bad).await.unwrap();
    good.prepare(Arc::new(|| Ok(()))).await.unwrap();
    assert!(bad.poll(poll()).await.is_err());
    let sample = good.poll(poll()).await.unwrap();
    sample.check(driver.descriptor()).unwrap();
    let Sample::Scalar(mut readings) = sample else {
        panic!("scalar sample expected");
    };
    assert_eq!(readings[0].value, 21.5);
    readings[0].unit = "K".into();
    assert!(Sample::Scalar(readings).check(driver.descriptor()).is_err());
    let cancelled = PollContext {
        check: Arc::new(|| Err(SensorError::Cancelled)),
        ..poll()
    };
    assert_eq!(good.poll(cancelled).await, Err(SensorError::Cancelled));
    good.close().await.unwrap();
}

#[test]
fn samples_require_utc_intervals_and_integer_hz() {
    let shifted = Interval {
        started_at: "2026-01-01T03:00:00+03:00".into(),
        ..interval()
    };
    assert!(shifted.check().is_err());
    let mut body = json!({"frequencies_hz":[1,2],"levels":[-90.0,-80.0],"level_unit":"dBm",
        "interval":interval(),"settings":{}});
    Sample::Spectrum(body.clone()).check(&analyzer()).unwrap();
    body["frequencies_hz"][0] = json!(1.5);
    assert!(Sample::Spectrum(body).check(&analyzer()).is_err());
}

#[test]
fn combinations_accept_mixed_instances_and_check_links() {
    let registry = registry();
    let link = |from: &str, to: &str| Link {
        kind: "ambient".into(),
        from: from.into(),
        to: to.into(),
    };
    let base = Combination {
        instances: vec![
            instance("a1", &analyzer(), Some("/dev/a")),
            instance("a2", &analyzer(), Some("/dev/b")),
            instance("c1", &climate(), None),
            instance("c2", &climate(), None),
        ],
        links: vec![link("a1", "c1"), link("a2", "c1")],
    };
    registry.validate_combination(&base).unwrap();
    let rejected = |change: &dyn Fn(&mut Combination)| {
        let mut combination = base.clone();
        change(&mut combination);
        assert!(registry.validate_combination(&combination).is_err());
    };
    rejected(&|c| c.instances.clear());
    rejected(&|c| c.instances[3].instance_id = "c1".into());
    rejected(&|c| c.instances[1].endpoint = Some("/dev/a".into()));
    rejected(&|c| {
        c.instances
            .push(instance("a3", &analyzer(), Some("/dev/c")))
    });
    rejected(&|c| c.links.push(link("a1", "c2")));
    rejected(&|c| c.links = vec![link("a1", "a2")]);
    rejected(&|c| c.links = vec![link("c1", "a1")]);
    rejected(&|c| c.links = vec![link("a1", "none")]);
    rejected(&|c| {
        c.instances = (0..=MAX_INSTANCES)
            .map(|i| instance(&i.to_string(), &climate(), None))
            .collect();
        c.links.clear();
    });
}
