//! Combinations built from the driver catalog start their streams together.
use super::*;

fn kit(id: &str, metadata: Value) -> Value {
    let mut setup = session(id);
    setup["metadata"] = metadata;
    let mut receiver = setup["streams"][0].clone();
    receiver["id"] = json!(format!("{id}-r"));
    let mut streams = vec![receiver];
    for index in 0..3 {
        let mut sim = setup["streams"][1].clone();
        sim["id"] = json!(format!("{id}-{index}"));
        streams.push(sim);
    }
    streams.push(
        json!({"id":format!("{id}-bad"),"session_id":id,"device":"Broken",
        "role":"spectrum_analyzer","state":"disconnected","level_unit":"dBm",
        "settings":{"adapter":"tinysa-sim","start_hz":200,"stop_hz":100}}),
    );
    setup["streams"] = json!(streams);
    setup
}

#[tokio::test]
async fn kit_streams_start_while_the_first_port_is_held_and_fail_alone() {
    let dir = tempfile::tempdir().unwrap();
    let factory = Factory::new(false);
    factory.pause_open.store(true, Ordering::Release);
    let node = core(dir.path(), factory.clone()).await;
    let archive = node.archive().unwrap();
    archive
        .create_session(kit(
            "kit",
            json!({"receive_only":true,"sensor_kit":{"version":1,"start":"parallel","links":[]}}),
        ))
        .await
        .unwrap();
    let manager = node.devices.as_ref().unwrap().clone();
    let starter = tokio::spawn(async move { manager.start_session("kit").await });
    tokio::time::timeout(Duration::from_secs(5), async {
        for index in 0..3 {
            let id = format!("kit-{index}");
            while archive
                .list_sweeps("kit", Some(&id), 1)
                .await
                .unwrap()
                .is_empty()
            {
                tokio::time::sleep(Duration::from_millis(10)).await;
            }
        }
    })
    .await
    .expect("later streams acquire while the first port is held");
    assert!(!starter.is_finished());
    factory.open_release.add_permits(1);
    let workers = starter.await.unwrap().unwrap();
    assert_eq!(workers.len(), 5);
    for worker in &workers {
        if worker.stream_id == "kit-bad" {
            assert_eq!(worker.state, "error");
            assert!(worker.last_error.is_some());
        } else {
            assert!(worker.alive, "{}", worker.stream_id);
        }
    }
    node.close().await.unwrap();
}

#[tokio::test]
async fn other_sessions_keep_sequential_startup() {
    let dir = tempfile::tempdir().unwrap();
    let factory = Factory::new(false);
    factory.pause_open.store(true, Ordering::Release);
    let node = core(dir.path(), factory.clone()).await;
    let archive = node.archive().unwrap();
    archive
        .create_session(kit("plain", json!({"sensor_kit":{"version":1}})))
        .await
        .unwrap();
    let manager = node.devices.as_ref().unwrap().clone();
    let starter = tokio::spawn(async move { manager.start_session("plain").await });
    tokio::time::sleep(Duration::from_millis(200)).await;
    assert!(
        archive
            .list_sweeps("plain", Some("plain-0"), 1)
            .await
            .unwrap()
            .is_empty()
    );
    factory.open_release.add_permits(1);
    assert_eq!(starter.await.unwrap().unwrap().len(), 5);
    node.close().await.unwrap();
}
