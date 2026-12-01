//! All three native profiles against independent deterministic duplex peers.
use super::*;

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
    node.close().await.unwrap();
}
