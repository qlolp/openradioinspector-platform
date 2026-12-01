//! All three native profiles against independent deterministic duplex peers.
use super::*;

async fn verify_two_busy_duty_clients(node: &Arc<Core>) {
    use crate::duty_evidence_tests::call;
    let qos = &node.background.as_ref().unwrap().qos;
    let route = "/api/v1/sessions/three/duty-evidence";
    let first = format!("{route}?frequency_hz=100000");
    let second = format!("{route}?frequency_hz=100000000");
    let held = node.research_pool.try_reserve().unwrap();
    assert!(!qos.under_acquisition_pressure());
    // The tinySA peer is holding its next reply; its most recent committed
    // ID is stable while the two clients choose different frequencies.
    let latest_tiny = node
        .archive()
        .unwrap()
        .list_sweeps("three", Some("a"), 1)
        .await
        .unwrap()
        .remove(0);
    let (left, right) = tokio::join!(call(node, &first, None), call(node, &second, None));
    for ((status, envelope), index) in [(left, 0), (right, 1)] {
        assert_eq!(status, 200, "{envelope}");
        let view = &envelope["data"];
        assert_eq!(view["evidence_source"], "live_committed_heads");
        assert_eq!(view["analysis_state"], "deferred_analysis_busy");
        assert_eq!(view["sources"][0]["source_id"], latest_tiny["id"]);
        assert_eq!(view["alert"], false);
        assert_eq!(view["classification"], "observed");
        let row = &view["sources"][index];
        assert_eq!(row["quality"], "measured");
        assert_eq!(row["candidate"], false);
        assert_eq!(row["baseline_source_ids"], json!([]));
        assert!(row["baseline_p95_dbm"].is_null());
        let original = call(node, row["source_href"].as_str().unwrap(), None).await;
        assert_eq!(original.0, 200);
        assert_eq!(original.1["data"]["id"], row["source_id"]);
        assert_eq!(original.1["data"]["interval"], row["interval"]);
    }
    assert!(node.research_pool.try_reserve().is_err());
    let historical = format!("{first}&at=2026-01-01T00:00:00Z");
    let (status, error) = call(node, &historical, None).await;
    assert_eq!(status, 503);
    assert_eq!(error["error"]["code"], "duty_evidence_busy");
    let (status, error) = call(node, "/api/v1/sessions/no-live-layout/duty-evidence", None).await;
    assert_eq!(status, 503);
    assert_eq!(error["error"]["code"], "duty_evidence_busy");
    drop(held);
    let mut registrations = vec![];
    while let Ok(guard) = qos.register(ori_runtime::worker::Cancellation::default()) {
        registrations.push(guard);
    }
    assert!(!qos.under_acquisition_pressure());
    let (status, full) = call(node, route, None).await;
    assert_eq!(status, 200, "{full}");
    assert_eq!(full["data"]["analysis_state"], "deferred_analysis_busy");
    drop(registrations);
}

struct ThreePorts {
    tiny: Arc<Factory>,
    receiver: Arc<Factory>,
}
impl TransportFactory for ThreePorts {
    fn identity(&self, stream: &DeviceStream) -> DeviceResult<String> {
        Ok(stream.port.clone().expect("explicit fixture port"))
    }
    fn open<'a>(&'a self, stream: &'a DeviceStream) -> DeviceFuture<'a, BoxTransport> {
        match stream.id.as_str() {
            "a" => self.tiny.open(stream),
            "r" => self.receiver.open(stream),
            _ => Box::pin(async {
                let (host, mut peer) = tokio::io::duplex(2048);
                tokio::spawn(async move {
                    let mut query = [0; 4];
                    peer.read_exact(&mut query).await.unwrap();
                    assert_eq!(&query, b"#\x04C0");
                    peer.write_all(b"RF Explorer 01.34 27-Apr-22 01.04.05\r\n#C2-M:003,005,01.34\r\n#C2-F:0100000,0010000,0000,-118,0112,1,000,0015000,2700000,0600000,00015,0000,000\r\n").await.unwrap();
                    let frame = [b"$S\x70".as_slice(), &[162; 112], b"\r\n"].concat();
                    while peer.write_all(&frame).await.is_ok() {
                        tokio::time::sleep(Duration::from_millis(30)).await;
                    }
                });
                Ok(Box::new(host) as BoxTransport)
            }),
        }
    }
}

#[tokio::test]
async fn duty_three_independent_native_profiles_acquire_while_first_port_is_slow() {
    let dir = tempfile::tempdir().unwrap();
    let ports = Arc::new(ThreePorts {
        tiny: Factory::new(false),
        receiver: Factory::new(false),
    });
    *ports.tiny.pause_command.lock().unwrap() = "scan 100k 100020 3 3".into();
    ports.tiny.pause_open.store(true, Ordering::Release);
    let mut config = CoreConfig::live(dir.path());
    config.devices.transport = Some(ports.clone());
    let node = Core::open(config).await.unwrap();
    let mut setup = session("three");
    setup["metadata"] = json!({"duty_plan":"coverage_split","receive_only":true});
    let mut tiny = setup["streams"][1].clone();
    tiny["port"] = json!("duplex-tiny");
    tiny["settings"] = json!({"adapter":"tinysa-serial","start_hz":100_000,"stop_hz":100_020,"points":3,"rbw_hz":10_000,"period_s":0.03});
    let mut ar = setup["streams"][0].clone();
    ar["settings"] = json!({"adapter":"ardv1-serial","frequency_hz":100_000,"mode":"FM","receiver_profile":"ardv1-monitor-v1","monitoring_rx_readback":true,"period_s":0.05});
    let rf = json!({"id":"b","session_id":"three","device":"RF Explorer 3G Combo","port":"duplex-rf",
        "role":"spectrum_analyzer","level_unit":"dBm","settings":{"adapter":"rf-explorer-3g-serial","start_hz":100_000_000,"stop_hz":101_110_000,"period_s":0.03}});
    setup["streams"] = json!([tiny, rf, ar]);
    crate::duty_evidence::validate_plan(&setup["metadata"], setup["streams"].as_array().unwrap())
        .unwrap();
    let archive = node.archive().unwrap();
    archive.create_session(setup).await.unwrap();
    let manager = node.devices.as_ref().unwrap().clone();
    let starter = tokio::spawn(async move { manager.start_session("three").await });
    tokio::time::timeout(Duration::from_secs(2), async {
        loop {
            let r = archive
                .list_observations("three", Some("r"), 1)
                .await
                .unwrap();
            let b = archive.list_sweeps("three", Some("b"), 1).await.unwrap();
            if !r.is_empty() && !b.is_empty() {
                assert!(ori_archive::verified_receiver_readback(&r[0]));
                assert_eq!(b[0]["settings"]["detector"], "normal");
                let mut original = b[0].clone();
                assert!(ori_monitoring::rfe::normal_readback(&original["settings"]));
                original["settings"]["generator_output"] = json!("on");
                assert!(!ori_monitoring::rfe::normal_readback(&original["settings"]));
                break;
            }
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
    })
    .await
    .expect("the AR and RF streams commit while tinySA open is paused");
    ports.tiny.open_release.add_permits(1);
    assert!(
        starter
            .await
            .unwrap()
            .unwrap()
            .iter()
            .all(|worker| worker.alive)
    );
    tokio::time::timeout(Duration::from_secs(2), async {
        while archive
            .list_sweeps("three", Some("a"), 1)
            .await
            .unwrap()
            .is_empty()
        {
            tokio::task::yield_now().await
        }
    })
    .await
    .unwrap();
    let original = archive
        .list_sweeps("three", Some("a"), 1)
        .await
        .unwrap()
        .remove(0);
    let settings = &original["settings"];
    assert_eq!(settings["generator_output"], "off");
    assert_eq!(settings["generator_output_source"], "command_acknowledged");
    assert_eq!(settings["generator_output_readback"], false);
    assert_eq!(settings["rbw_applied_state"], "unknown");
    assert!(settings.get("device_mode").is_none());
    let query = BTreeMap::from([
        (
            "at".to_owned(),
            original["interval"]["ended_at"]
                .as_str()
                .unwrap()
                .to_owned(),
        ),
        ("frequency_hz".to_owned(), "100010".to_owned()),
    ]);
    let evidence = crate::duty_evidence::read(&node, "three", &query)
        .await
        .unwrap();
    let row = &evidence["sources"][0];
    assert_eq!(row["source_id"], original["id"]);
    assert_eq!(row["quality"], "insufficient_baseline", "{row}");
    assert_eq!(row["coverage"], "measured");
    let manager = node.devices.as_ref().unwrap();
    tokio::time::timeout(Duration::from_secs(3), async {
        while manager
            .list(Some("three"))
            .await
            .unwrap()
            .iter()
            .any(|w| w.measurements < 12)
        {
            tokio::time::sleep(Duration::from_millis(30)).await;
        }
    })
    .await
    .unwrap();
    ports.tiny.pause_poll.store(true, Ordering::Release);
    tokio::time::timeout(Duration::from_secs(2), async {
        while ports.tiny.poll_started.load(Ordering::Acquire) == 0 {
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
    })
    .await
    .unwrap();
    let qos = &node.background.as_ref().unwrap().qos;
    verify_two_busy_duty_clients(&node).await;
    // Calibrated observers close derivative admission on the real pending serial read.
    tokio::time::timeout(Duration::from_secs(15), async {
        while !qos.status().acquisition_pressure {
            tokio::time::sleep(Duration::from_millis(100)).await;
        }
    })
    .await
    .unwrap();
    let held = node.research_pool.try_reserve().unwrap();
    let latest = BTreeMap::from([("frequency_hz".to_owned(), "100000".to_owned())]);
    let bytes_before = qos.status().logical_bytes;
    let cached = crate::duty_evidence::read(&node, "three", &latest)
        .await
        .unwrap();
    assert_eq!(qos.status().logical_bytes, bytes_before);
    assert_eq!(cached["analysis_state"], "deferred_acquisition_pressure");
    assert_eq!(cached["evidence_source"], "live_committed_heads");
    let last_tiny = cached["sources"][0]["source_id"].clone();
    let first_rx = cached["sources"][2]["source_id"].clone();
    assert_eq!(cached["sources"][2]["quality"], "measured");
    tokio::time::timeout(Duration::from_secs(13), async {
        loop {
            let workers = manager.list(Some("three")).await.unwrap();
            let tiny = workers
                .iter()
                .find(|worker| worker.stream_id == "a")
                .unwrap();
            let phase = &tiny.current["acquisition"];
            assert_eq!(phase["phase"], "poll");
            assert!(tiny.alive);
            assert_eq!(tiny.consecutive_errors, 0);
            if phase["freshness"] == "stale" {
                assert!(phase["last_commit_age_seconds"].as_f64().unwrap() >= 10.);
                break;
            }
            tokio::time::sleep(Duration::from_millis(200)).await;
        }
    })
    .await
    .unwrap();
    let later = crate::duty_evidence::read(&node, "three", &latest)
        .await
        .unwrap();
    assert_eq!(later["sources"][0]["source_id"], last_tiny);
    assert_eq!(later["sources"][0]["quality"], "stale");
    assert_eq!(later["sources"][0]["baseline_source_ids"], json!([]));
    assert_ne!(later["sources"][2]["source_id"], first_rx);
    assert_eq!(later["sources"][2]["quality"], "measured");
    let original_rx = archive
        .get_observation(later["sources"][2]["source_id"].as_str().unwrap())
        .await
        .unwrap()
        .unwrap();
    assert_eq!(
        original_rx["level"].as_f64(),
        later["sources"][2]["level"].as_f64()
    );
    assert_eq!(original_rx["interval"], later["sources"][2]["interval"]);
    let default_cursor = crate::duty_evidence::read(&node, "three", &BTreeMap::new())
        .await
        .unwrap();
    assert_eq!(
        default_cursor["frequency_hz"], 100_000_000,
        "default cursor should use the fresh RF Explorer original in its separate band"
    );
    assert_eq!(default_cursor["sources"][1]["quality"], "measured");
    assert_eq!(default_cursor["classification"], "observed");
    assert_eq!(default_cursor["sources"][0]["source_id"], last_tiny);
    assert_eq!(default_cursor["sources"][0]["coverage"], "unmeasured");
    let rf_query = BTreeMap::from([("frequency_hz".to_owned(), "100000000".to_owned())]);
    let rf = crate::duty_evidence::read(&node, "three", &rf_query)
        .await
        .unwrap();
    assert_eq!(rf["sources"][1]["quality"], "measured");
    assert_eq!(rf["sources"][1]["candidate"], false);
    assert_eq!(rf["sources"][2]["coverage"], "unmeasured");
    assert!(
        crate::duty_evidence::read(&node, "three", &query)
            .await
            .is_err(),
        "a historical cursor cannot serve current originals"
    );
    drop(held);
    ports.tiny.pause_poll.store(false, Ordering::Release);
    ports.tiny.poll_release.add_permits(1);
    tokio::time::timeout(Duration::from_secs(8), async {
        while qos.status().acquisition_pressure {
            tokio::time::sleep(Duration::from_millis(100)).await;
        }
    })
    .await
    .unwrap();
    let recovered = crate::duty_evidence::read(&node, "three", &latest)
        .await
        .unwrap();
    assert!(recovered["analysis_state"].is_null());
    assert_ne!(recovered["sources"][0]["source_id"], last_tiny);
    node.close().await.unwrap();
}

#[tokio::test]
async fn expired_tiny_scan_releases_port_for_identified_restart() {
    let dir = tempfile::tempdir().unwrap();
    let factory = Factory::new(false);
    *factory.pause_command.lock().unwrap() = "scan 100k 100020 3 3".into();
    let mut config = CoreConfig::live(dir.path());
    config.devices.transport = Some(factory.clone());
    // A short injected deadline exercises the same failure path as 90 s on hardware.
    config.devices.io_limits.scan_timeout = Duration::from_millis(400);
    let node = Core::open(config).await.unwrap();
    let mut setup = session("timeout");
    setup["streams"][1]["settings"] = json!({"adapter":"tinysa-serial","start_hz":100_000,"stop_hz":100_020,"points":3,"rbw_hz":10_000,"period_s":0.03});
    setup["streams"][1]["port"] = json!("fixture-tiny");
    let archive = node.archive().unwrap();
    archive.create_session(setup).await.unwrap();
    let manager = node.devices.as_ref().unwrap();
    manager
        .start_stream(
            "timeout",
            "a",
            manager.public_gate(Target::new("timeout", "a")),
        )
        .await
        .unwrap();
    until(|| {
        factory
            .commands
            .lock()
            .unwrap()
            .iter()
            .any(|command| command.starts_with("scan "))
    })
    .await;
    factory.pause_poll.store(true, Ordering::Release);
    until(|| factory.poll_started.load(Ordering::Acquire) > 0).await;
    tokio::time::timeout(Duration::from_secs(3), async {
        loop {
            let workers = manager.list(Some("timeout")).await.unwrap();
            let worker = workers.iter().find(|w| w.stream_id == "a").unwrap();
            if !worker.alive && worker.state == "error" {
                assert_eq!(worker.consecutive_errors, 1);
                assert!(
                    worker
                        .last_error
                        .as_deref()
                        .unwrap()
                        .contains("deadline exceeded")
                );
                break;
            }
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
    })
    .await
    .unwrap();
    let old = archive.list_sweeps("timeout", Some("a"), 1).await.unwrap()[0]["id"].clone();
    factory.pause_poll.store(false, Ordering::Release);
    factory.poll_release.add_permits(1);
    manager
        .start_stream(
            "timeout",
            "a",
            manager.public_gate(Target::new("timeout", "a")),
        )
        .await
        .unwrap();
    tokio::time::timeout(Duration::from_secs(2), async {
        while archive.list_sweeps("timeout", Some("a"), 1).await.unwrap()[0]["id"] == old {
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
    })
    .await
    .unwrap();
    assert_eq!(factory.opens.load(Ordering::Acquire), 2);
    assert_eq!(
        factory
            .commands
            .lock()
            .unwrap()
            .iter()
            .filter(|command| command.as_str() == "info")
            .count(),
        2
    );
    node.close().await.unwrap();
}
