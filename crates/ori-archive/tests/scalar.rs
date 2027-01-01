use ori_archive::{
    Archive, ArchiveConfig, ArchiveError, ScalarQuery, compact_archive, materialize_archive,
    restore_backup,
};
use serde_json::{Value, json};

fn session() -> Value {
    json!({"id":"s","name":"Scalars","created_at":"2026-11-11T00:00:00Z","streams":[
        {"id":"probe","device":"probe","role":"sensor","level_unit":"mixed"},
        {"id":"rx","device":"rx","role":"receiver","level_unit":"dBm"}]})
}
fn reading(id: &str, channel: &str, value: f64) -> Value {
    json!({"id":id,"session_id":"s","stream_id":"probe","channel":channel,"value":value,
        "unit":"°C","quality":"good","adapter":"probe-sim","simulated":true,
        "interval":{"started_at":"2026-11-11T03:00:00+03:00","ended_at":"2026-11-11T00:00:01Z"}})
}
fn query() -> ScalarQuery {
    ScalarQuery {
        session_id: "s".into(),
        stream_id: "probe".into(),
        channel: None,
        before: None,
        limit: 10,
    }
}
async fn open(path: &std::path::Path) -> Archive {
    let archive = Archive::open(ArchiveConfig::new(path)).unwrap();
    archive.create_session(session()).await.unwrap();
    archive
}
fn ids(page: &Value) -> Vec<&str> {
    page["items"]
        .as_array()
        .unwrap()
        .iter()
        .map(|i| i["id"].as_str().unwrap())
        .collect()
}

#[tokio::test]
async fn readings_round_trip_exactly_through_reopen_backup_and_conversion() {
    let temp = tempfile::tempdir().unwrap();
    let path = temp.path().join("archive.sqlite");
    let archive = open(&path).await;
    let batch = archive
        .append_scalars(vec![
            reading("a", "temp", -0.0),
            reading("b", "temp", 1.0000000000000002),
        ])
        .await
        .unwrap();
    assert_eq!(batch.events.len(), 1);
    assert_eq!(batch.events[0]["event_type"], "scalar.received");
    assert_eq!(
        batch.items[0]["interval"]["started_at"],
        "2026-11-11T00:00:00.000000Z"
    );
    let backup = temp.path().join("backup");
    archive.backup(&backup).await.unwrap();
    archive.close().await.unwrap();
    let restored = temp.path().join("restored.sqlite");
    restore_backup(&backup, &restored).unwrap();
    let compact = temp.path().join("compact.sqlite");
    compact_archive(&path, &compact).unwrap();
    let plain = temp.path().join("plain.sqlite");
    materialize_archive(&compact, &plain).unwrap();
    for file in [&path, &restored, &compact, &plain] {
        let archive = Archive::open(ArchiveConfig::new(file)).unwrap();
        let page = archive.scalar_measurements(query()).await.unwrap();
        assert_eq!(page["items"][0], batch.items[1]);
        assert_eq!(
            page["items"][1]["value"].as_f64().unwrap().to_bits(),
            (-0.0_f64).to_bits()
        );
        archive.close().await.unwrap();
    }
}

#[tokio::test]
async fn pages_filters_and_latest_per_channel() {
    let temp = tempfile::tempdir().unwrap();
    let archive = open(&temp.path().join("archive.sqlite")).await;
    archive
        .append_scalars(vec![
            reading("1", "b", 1.0),
            reading("2", "a", 2.0),
            reading("3", "b", 3.0),
        ])
        .await
        .unwrap();
    let first = archive
        .scalar_measurements(ScalarQuery {
            limit: 2,
            ..query()
        })
        .await
        .unwrap();
    assert_eq!(ids(&first), ["3", "2"]);
    let rest = archive
        .scalar_measurements(ScalarQuery {
            before: first["next_before"].as_i64(),
            ..query()
        })
        .await
        .unwrap();
    assert_eq!(ids(&rest), ["1"]);
    assert!(rest.get("next_before").is_none());
    let only = archive
        .scalar_measurements(ScalarQuery {
            channel: Some("b".into()),
            ..query()
        })
        .await
        .unwrap();
    assert_eq!(ids(&only), ["3", "1"]);
    assert_eq!(
        ids(&archive.latest_scalars("s", "probe").await.unwrap()),
        ["2", "3"]
    );
    assert!(ids(&archive.latest_scalars("other", "probe").await.unwrap()).is_empty());
    for limit in [0, 1001] {
        assert!(
            archive
                .scalar_measurements(ScalarQuery { limit, ..query() })
                .await
                .is_err()
        );
    }
    archive.close().await.unwrap();
}

#[tokio::test]
async fn invalid_or_conflicting_batches_leave_nothing() {
    let temp = tempfile::tempdir().unwrap();
    let archive = open(&temp.path().join("archive.sqlite")).await;
    for (key, value) in [
        ("stream_id", json!("rx")),
        ("unit", json!("K")),
        ("quality", json!("fine")),
        ("channel", json!("Bad Name")),
        ("value", json!("1")),
        ("extra", json!(1)),
        (
            "interval",
            json!({"started_at":"2026-11-11T00:00:02Z","ended_at":"2026-11-11T00:00:01Z"}),
        ),
    ] {
        let mut bad = reading("bad", "temp", 1.0);
        bad[key] = value;
        assert!(
            archive
                .append_scalars(vec![reading("ok", "temp", 1.0), bad])
                .await
                .is_err(),
            "{key}"
        );
    }
    assert!(archive.append_scalars(vec![]).await.is_err());
    assert!(ids(&archive.scalar_measurements(query()).await.unwrap()).is_empty());
    archive.close().await.unwrap();
}

#[tokio::test]
async fn migration_adds_tables_and_refuses_unknown_or_corrupt_state() {
    let temp = tempfile::tempdir().unwrap();
    let path = temp.path().join("archive.sqlite");
    open(&path).await.close().await.unwrap();
    let db = rusqlite::Connection::open(&path).unwrap();
    let version = || -> i64 {
        db.query_row("PRAGMA user_version", [], |r| r.get(0))
            .unwrap()
    };
    let before = version();
    let tables = || -> i64 {
        db.query_row(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name GLOB 'ori_scalar_*'",
            [],
            |r| r.get(0),
        )
        .unwrap()
    };
    assert_eq!(tables(), 0);
    let archive = Archive::open(ArchiveConfig::new(&path)).unwrap();
    assert!(ids(&archive.scalar_measurements(query()).await.unwrap()).is_empty());
    assert!(ids(&archive.latest_scalars("s", "probe").await.unwrap()).is_empty());
    archive.backup(&temp.path().join("empty")).await.unwrap();
    assert!(archive.get_session("s").await.unwrap().is_some());
    archive
        .append_scalars(vec![reading("a", "temp", 1.0)])
        .await
        .unwrap();
    assert_eq!((tables(), version()), (2, before));
    db.execute(
        "UPDATE ori_scalar_measurements SET value_bits_le=?",
        [f64::NAN.to_le_bytes().to_vec()],
    )
    .unwrap();
    assert!(archive.scalar_measurements(query()).await.is_err());
    assert!(archive.backup(&temp.path().join("copy")).await.is_err());
    archive.close().await.unwrap();
    db.execute("UPDATE ori_scalar_schema SET version=2", [])
        .unwrap();
    assert!(matches!(
        Archive::open(ArchiveConfig::new(&path)),
        Err(ArchiveError::UnsupportedSchema {
            domain: "scalar",
            version: 2
        })
    ));
    db.execute("DROP TABLE ori_scalar_schema", []).unwrap();
    assert!(Archive::open(ArchiveConfig::new(&path)).is_err());
}

#[tokio::test]
async fn sensor_streams_keep_a_baseline_role_in_storage() {
    let temp = tempfile::tempdir().unwrap();
    let archive = open(&temp.path().join("archive.sqlite")).await;
    let saved = archive.get_session("s").await.unwrap().unwrap();
    assert_eq!(saved["streams"][0]["role"], "simulator");
    assert_eq!(
        saved["streams"][0]["capabilities"],
        json!(["ori.sensor.v1"])
    );
    assert!(ori_archive::is_sensor_stream(&saved["streams"][0]));
    assert!(!ori_archive::is_sensor_stream(&saved["streams"][1]));
    let mut bad = session();
    bad["id"] = json!("bad");
    bad["streams"][0]["capabilities"] = json!("x");
    assert!(archive.create_session(bad).await.is_err());
}
