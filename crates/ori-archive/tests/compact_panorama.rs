use ori_archive::{
    Archive, ArchiveConfig, EventDraft, Mutation, init_compact_archive, materialize_archive,
    materialize_stopped_archive, restore_backup, verify_backup,
};
use rusqlite::Connection;
use serde_json::{Value, json};
use std::{fs, path::Path, process::Command};

fn fixture() -> Value {
    ori_archive::parse_json_value(
        include_bytes!("../../../contracts/fixtures/measurement-v1.json"),
        65536,
    )
    .unwrap()
}

fn inspect(path: &Path, version: i64) {
    let db = Connection::open(path).unwrap();
    assert_eq!(
        db.query_row("PRAGMA user_version", [], |row| row.get::<_, i64>(0))
            .unwrap(),
        version
    );
    let raw: String = db.query_row("SELECT payload_json FROM events WHERE event_type='sweep.received' ORDER BY sequence LIMIT 1",
                                  [], |row| row.get(0)).unwrap();
    assert_eq!(raw.contains("\"frequencies_hz\""), version == 6);
    assert_eq!(raw.contains("\"levels\""), version == 6);
}

fn python(script: &str, paths: &[&Path]) -> Vec<u8> {
    let output =
        Command::new(std::env::var_os("ORI_TEST_PYTHON").unwrap_or_else(|| "python".into()))
            .args(["-c", script])
            .args(paths)
            .env("PYTHONDONTWRITEBYTECODE", "1")
            .env("OPENBLAS_NUM_THREADS", "1")
            .env("OMP_NUM_THREADS", "1")
            .current_dir(concat!(env!("CARGO_MANIFEST_DIR"), "/../.."))
            .output()
            .unwrap();
    assert!(
        output.status.success(),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
    output.stdout
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn compact_a_python_v6_snapshot_and_rollback_native_post_switch_events() {
    let temp = tempfile::tempdir().unwrap();
    let source = temp.path().join("old.sqlite");
    let working = temp.path().join("working.sqlite");
    let rollback = temp.path().join("rollback.sqlite");
    python(
        r#"
import sys
from contextlib import closing
from radioinspector.session_store import SQLiteSessionStore
from tests.test_compact_panorama_events import record
with closing(SQLiteSessionStore(sys.argv[1])) as store:
    record(store)
"#,
        &[&source],
    );
    inspect(&source, 6);
    ori_archive::compact_archive(&source, &working).unwrap();
    inspect(&source, 6);
    inspect(&working, 7);
    assert!(ori_archive::compact_archive(&source, &working).is_err());

    let archive = Archive::open(ArchiveConfig::new(&working)).unwrap();
    let before = archive.events(0, 16).await.unwrap();
    assert_eq!(before.len(), 2);
    let mut next = fixture()["sweep"].clone();
    next["id"] = json!("post-switch");
    let new = archive.append_sweeps(vec![next]).await.unwrap().events;
    let full = archive.events(0, 16).await.unwrap();
    assert_eq!(archive.events(2, 16).await.unwrap(), new);
    archive.close().await.unwrap();
    materialize_stopped_archive(&working, &rollback).unwrap();
    inspect(&rollback, 6);
    let reader = Archive::open(ArchiveConfig::new(&rollback)).unwrap();
    assert_eq!(reader.events(0, 16).await.unwrap(), full);
    reader.close().await.unwrap();
    let read = python(
        r#"
import json, sys
from contextlib import closing
from radioinspector.contracts import to_primitive
from radioinspector.session_store import SQLiteSessionStore
with closing(SQLiteSessionStore(sys.argv[1])) as store:
    events = [to_primitive(event) for event in store.events()]
    assert store.get_sweep('post-switch').levels[1].hex() == '-0x0.0p+0'
    print(json.dumps(events))
"#,
        &[&rollback],
    );
    assert_eq!(
        ori_archive::parse_json_value(&read, 65536).unwrap(),
        json!(full)
    );
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn stopped_export_preserves_committed_wal_and_refuses_a_pinned_reader() {
    let temp = tempfile::tempdir().unwrap();
    let source = temp.path().join("source.sqlite");
    let converted = temp.path().join("converted.sqlite");
    init_compact_archive(&source).await.unwrap();
    let archive = Archive::open(ArchiveConfig::new(&source)).unwrap();
    let mut session = fixture()["session"].clone();
    session["created_at"] = json!("2026-11-11T00:00:00Z");
    archive.create_session(session).await.unwrap();
    archive
        .append_sweeps(vec![fixture()["sweep"].clone()])
        .await
        .unwrap();
    let events = archive.events(0, 20).await.unwrap();
    archive.close().await.unwrap();

    // Put a committed page solely in the WAL even if background maintenance just ran.
    let writer = Connection::open(&source).unwrap();
    writer
        .set_db_config(
            rusqlite::config::DbConfig::SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE,
            true,
        )
        .unwrap();
    writer
        .execute_batch("PRAGMA wal_autocheckpoint=0; PRAGMA application_id=424242")
        .unwrap();
    writer.close().unwrap();
    let wal = temp.path().join("source.sqlite-wal");
    assert!(fs::metadata(&wal).unwrap().len() > 32);
    let pinned =
        Connection::open_with_flags(&source, rusqlite::OpenFlags::SQLITE_OPEN_READ_ONLY).unwrap();
    pinned
        .execute_batch("BEGIN; SELECT COUNT(*) FROM events")
        .unwrap();
    assert!(materialize_stopped_archive(&source, &converted).is_err());
    assert!(!converted.exists());
    assert!(fs::metadata(&wal).unwrap().len() > 32);
    pinned.close().unwrap();

    materialize_stopped_archive(&source, &converted).unwrap();
    for (name, file, version) in [("source", &source, 7), ("converted", &converted, 6)] {
        for suffix in ["-wal", "-shm", "-journal"] {
            assert!(!temp.path().join(format!("{name}.sqlite{suffix}")).exists());
        }
        // Open the main file alone in a new directory, just as the old package would.
        let directory = tempfile::tempdir().unwrap();
        let standalone = directory.path().join("sessions.sqlite3");
        fs::copy(file, &standalone).unwrap();
        inspect(&standalone, version);
        let db = Connection::open(&standalone).unwrap();
        assert_eq!(
            db.query_row("PRAGMA application_id", [], |row| row.get::<_, i64>(0))
                .unwrap(),
            424242
        );
        db.close().unwrap();
        let checked = Archive::open(ArchiveConfig::new(&standalone)).unwrap();
        assert_eq!(checked.events(0, 20).await.unwrap(), events);
        checked.close().await.unwrap();
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn captured_replayed_restarted_backed_up_and_materialized_events_match_under_both_readers() {
    let temp = tempfile::tempdir().unwrap();
    let live = temp.path().join("live.sqlite");
    init_compact_archive(&live).await.unwrap();
    let archive = Archive::open(ArchiveConfig::new(&live)).unwrap();
    let mut session = fixture()["session"].clone();
    session["created_at"] = json!("2026-11-11T00:00:00Z");
    archive.create_session(session).await.unwrap();
    let mut sweep = fixture()["sweep"].clone();
    sweep["interval"]["ticks"] = json!(9_007_199_254_740_993_i64);
    sweep["vendor"] = json!({"$serde_json::private::Number":"literal"});
    let emitted = archive.append_sweeps(vec![sweep]).await.unwrap().events;
    let note = EventDraft::now("operator.note", None, json!({"ori_sweep_ref_v1":"literal"}));
    archive.apply(vec![Mutation::Event(note)]).await.unwrap();
    let expected = archive.events(0, 10).await.unwrap();
    assert_eq!(emitted[0], expected[1]);
    assert_eq!(archive.latest_events(2).await.unwrap(), expected[1..]);
    assert_eq!(
        expected[1]["payload"]["sweep"]["levels"][1]
            .as_f64()
            .unwrap()
            .to_bits(),
        (-0.0_f64).to_bits()
    );
    assert_eq!(
        expected[1]["payload"]["sweep"]["vendor"]["$serde_json::private::Number"],
        "literal"
    );
    assert_eq!(
        expected[1]["payload"]["sweep"]["interval"]["started_at"],
        "2026-11-11T12:00:00.123456Z"
    );
    let export = ori_archive::SnapshotExport::open_live(
        archive.clone(),
        ori_archive::SnapshotExportQuery {
            session_id: "fixture-сессия".into(),
            stream_id: Some("spectrum/one".into()),
        },
        Default::default(),
    )
    .unwrap();
    let record = export.next_record().await.unwrap().unwrap().value;
    for field in [
        "id",
        "session_id",
        "stream_id",
        "frequencies_hz",
        "levels",
        "level_unit",
        "settings",
    ] {
        assert_eq!(record[field], expected[1]["payload"]["sweep"][field]);
    }
    assert_eq!(
        record["levels"][1].as_f64().unwrap().to_bits(),
        (-0.0_f64).to_bits()
    );
    assert!(export.next_record().await.unwrap().is_none());
    export.close().await.unwrap();
    inspect(&live, 7);
    let bundle = temp.path().join("bundle");
    let restored = temp.path().join("restored");
    let converted = temp.path().join("converted");
    let portable = temp.path().join("portable");
    assert!(
        fs::metadata(temp.path().join("live.sqlite-wal"))
            .unwrap()
            .len()
            > 0
    );
    archive.backup(&bundle).await.unwrap();
    assert_eq!(verify_backup(&bundle).unwrap()["archive_schema"], 7);
    restore_backup(&bundle, &restored).unwrap();
    materialize_archive(&live, &converted).unwrap();
    archive.export_portable(&portable).await.unwrap();
    archive.close().await.unwrap();
    for (path, version) in [(&live, 7), (&restored, 7), (&portable, 6), (&converted, 6)] {
        inspect(path, version);
        let reader = Archive::open(ArchiveConfig::new(path)).unwrap();
        assert_eq!(reader.events(0, 10).await.unwrap(), expected);
        reader.close().await.unwrap();
    }
    let read = python(
        r#"
import json, struct, sys
from radioinspector.session_store import SQLiteSessionStore
from radioinspector.contracts import to_primitive
db = SQLiteSessionStore(sys.argv[1])
events = [to_primitive(e) for e in db.events(after=1)]
assert struct.pack('>d',events[0]['payload']['sweep']['levels'][1]).hex() == '8000000000000000'
print(json.dumps(events))
db.close()
"#,
        &[&live],
    );
    assert_eq!(
        ori_archive::parse_json_value(&read, 65536).unwrap(),
        json!(expected[1..])
    );
    assert!(materialize_archive(&live, &live).is_err());
    assert!(init_compact_archive(&live).await.is_err());
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn python_source_round_trips_and_corruption_is_rejected_before_publication() {
    let temp = tempfile::tempdir().unwrap();
    let path = temp.path().join("python.sqlite");
    let output = python(
        r#"
import json, sys
from radioinspector.session_store import SQLiteSessionStore
from tests.test_compact_panorama_events import record
store = SQLiteSessionStore(sys.argv[1], compact_sweep_events=True)
print(json.dumps(record(store)))
store.close()
"#,
        &[&path],
    );
    let expected = ori_archive::parse_json_value(&output, 65536).unwrap();
    let legacy = temp.path().join("legacy");
    materialize_archive(&path, &legacy).unwrap();
    for input in [&legacy, &path] {
        let reader = Archive::open(ArchiveConfig::new(input)).unwrap();
        assert_eq!(json!(reader.events(0, 10).await.unwrap()), expected);
        reader.close().await.unwrap();
    }
    let original = fs::read(&legacy).unwrap();
    let mut attempted = ArchiveConfig::new(&legacy);
    attempted.compact_sweep_events = true;
    assert!(Archive::open(attempted).is_err());
    assert_eq!(fs::read(&legacy).unwrap(), original);
    for (index, change) in [
        "UPDATE events SET ori_sweep_ref_v1='missing' WHERE sequence=1",
        "INSERT INTO sweeps SELECT 'other-sweep',session_id,stream_id,started_at,ended_at,frequencies_json,levels_json,level_unit,settings_json FROM sweeps;
         UPDATE events SET ori_sweep_ref_v1='other-sweep' WHERE sequence=1",
        "UPDATE events SET ori_sweep_ref_v1=NULL WHERE sequence=1",
        "UPDATE events SET ori_sweep_ref_v1=NULL, payload_json=char(32,9,10,13)||payload_json WHERE sequence=1",
        "UPDATE sweeps SET levels_json='[1,2,3,4]'",
        // Valid JSON with identical measurements and a different digest.
        "UPDATE sweeps SET levels_json=levels_json||char(32)",
        "UPDATE events SET event_type='other' WHERE sequence=1",
    ].iter().enumerate() {
        let source = temp.path().join(format!("bad-{index}"));
        fs::copy(&path,&source).unwrap();
        let db = Connection::open(&source).unwrap();
        db.execute_batch("PRAGMA foreign_keys=OFF").unwrap();
        db.execute_batch(change).unwrap();
        drop(db);
        let reader = Archive::open(ArchiveConfig::new(&source)).unwrap();
        assert!(reader.events(0, 1).await.is_err());
        assert_eq!(reader.events(1, 1).await.unwrap(), [expected[1].clone()]);
        assert!(reader.events(0,10).await.is_err());
        assert!(reader.latest_events(10).await.is_err());
        let backup = temp.path().join("rejected-backup");
        assert!(reader.backup(&backup).await.is_err());
        assert!(!backup.exists());
        reader.close().await.unwrap();
        let dest = temp.path().join("rejected");
        assert!(materialize_archive(&source,&dest).is_err());
        assert!(!dest.exists());
    }
    let fresh = temp.path().join("fresh");
    fs::write(temp.path().join("fresh-wal"), b"existing").unwrap();
    assert!(materialize_archive(&path, &fresh).is_err());
    assert!(init_compact_archive(&fresh).await.is_err());
    assert!(!fresh.exists());
}

#[tokio::test]
async fn both_writers_share_summary_rows_and_python_backfill_preserves_native_numbers() {
    for version in [6, 7] {
        let temp = tempfile::tempdir().unwrap();
        let path = temp.path().join("shared.sqlite");
        let mut config = ArchiveConfig::new(&path);
        config.compact_sweep_events = version == 7;
        let archive = Archive::open(config).unwrap();
        let fixture = fixture();
        let mut session = fixture["session"].clone();
        session["created_at"] = json!("2026-11-11T12:00:00Z");
        archive.create_session(session).await.unwrap();
        let mut native = fixture["sweep"].clone();
        native["id"] = json!("native");
        native["levels"] = json!([9007199254740993_i64, 9007199254740992_i64, 0, -1]);
        archive.append_sweeps(vec![native]).await.unwrap();
        archive.close().await.unwrap();
        python(
            r#"
import json, sys
from pathlib import Path
from radioinspector.session_store import SQLiteSessionStore
from radioinspector.session_service import SessionService
from radioinspector.sweep_summaries import backfill
fixture = json.loads(Path('contracts/fixtures/measurement-v1.json').read_text())
store = SQLiteSessionStore(sys.argv[1], compact_sweep_events=None)
service = SessionService(store=store)
try:
    page = service.sweep_summaries(fixture['session']['id'])
    assert page['items'][0]['peak_frequency_hz'] == 100000001
    with store._connection:
        store._connection.execute("DELETE FROM ori_sweep_summaries_v1 WHERE sweep_id='native'")
    assert backfill(store, 1) == 1
    service.ingest_sweep(fixture['sweep'])
finally:
    service.close()
"#,
            &[&path],
        );
        let archive = Archive::open(ArchiveConfig::new(&path)).unwrap();
        let sid = "fixture-сессия";
        let boundary = archive.sweep_ingestion_boundary(sid).await.unwrap();
        let page = archive
            .sweep_summaries(ori_archive::SweepQuery::session(sid), boundary)
            .await
            .unwrap();
        let native = page.items.iter().find(|row| row["id"] == "native").unwrap();
        assert_eq!(native["peak_level"], 9007199254740993_i64);
        let python = page
            .items
            .iter()
            .find(|row| row["id"] == fixture["sweep"]["id"])
            .unwrap();
        assert!(python["peak_level"].as_f64().unwrap().is_sign_negative());
        assert_eq!(python["peak_frequency_hz"], 100000002);
        archive.close().await.unwrap();
    }
}

#[tokio::test]
async fn sweep_receipt_byte_limit_is_exact_for_inline_and_compact_events() {
    let fixture = fixture();
    for compact in [false, true] {
        let directory = tempfile::tempdir().unwrap();
        let path = directory.path().join("budget.sqlite");
        let mut config = ArchiveConfig::new(&path);
        config.compact_sweep_events = compact;
        let archive = Archive::open(config).unwrap();
        let mut session = fixture["session"].clone();
        session["created_at"] = json!("2026-11-11T12:00:00Z");
        archive.create_session(session).await.unwrap();
        let mut sweep = fixture["sweep"].clone();
        sweep["id"] = json!("α-0");
        sweep["settings"]["site"] = json!("точка \"☀\"");
        let original = archive.append_sweeps(vec![sweep.clone()]).await.unwrap();
        let bytes = serde_json::to_vec(&original.events[0]).unwrap().len();
        archive.close().await.unwrap();
        for (index, budget) in [bytes - 1, bytes].into_iter().enumerate() {
            let mut config = ArchiveConfig::new(&path);
            config.max_response_bytes = budget;
            let archive = Archive::open(config).unwrap();
            sweep["id"] = json!(format!("α-{}", index + 1));
            let receipt = archive.append_sweeps(vec![sweep.clone()]).await.unwrap();
            assert_eq!(receipt.events_complete, budget == bytes);
            assert_eq!(receipt.events.len(), usize::from(budget == bytes));
            if let Some(event) = receipt.events.first() {
                assert_eq!(serde_json::to_vec(event).unwrap().len(), bytes);
                assert_eq!(event["payload"]["sweep"], receipt.items[0]);
            }
            archive.close().await.unwrap();
        }
    }
}

#[tokio::test]
async fn single_event_replay_preserves_wire_and_charges_the_whole_page() {
    use ori_contracts::{Envelope, to_json_vec};

    for version in [6, 7] {
        let temp = tempfile::tempdir().unwrap();
        let path = temp.path().join("events.sqlite");
        let mut config = ArchiveConfig::new(&path);
        config.compact_sweep_events = version == 7;
        let archive = Archive::open(config).unwrap();
        let mut source = fixture();
        source["session"]["created_at"] = json!("2026-11-11T12:00:00Z");
        archive
            .create_session(source["session"].take())
            .await
            .unwrap();
        source["sweep"]["settings"]["vendor"] = json!({
            "$serde_json::private::Number": "literal",
            "counter": 9_007_199_254_740_993_u64
        });
        let sweep = archive
            .append_sweeps(vec![source["sweep"].take()])
            .await
            .unwrap();
        let observation = archive
            .append_observations(vec![source["observation"].take()])
            .await
            .unwrap();
        let batch = archive.events(1, 2).await.unwrap();
        assert_eq!(
            batch,
            [sweep.events[0].clone(), observation.events[0].clone()]
        );
        for (after, event) in [(1, &batch[0]), (2, &batch[1])] {
            let page = archive.events(after, 1).await.unwrap();
            assert_eq!(page.as_slice(), std::slice::from_ref(event));
            // Reproduce the former json! envelope including its field order under preserve_order.
            let legacy = json!({
                "sequence": event["sequence"],
                "event_type": event["event_type"],
                "occurred_at": event["occurred_at"],
                "session_id": event["session_id"],
                "payload": event["payload"],
            });
            assert_eq!(
                to_json_vec(&Envelope::new(&page[0])).unwrap(),
                to_json_vec(&Envelope::new(legacy)).unwrap()
            );
        }
        let levels = &batch[0]["payload"]["sweep"]["levels"];
        assert_eq!(levels[1].as_f64().unwrap().to_bits(), (-0.0_f64).to_bits());
        assert_eq!(
            levels[2].as_f64().unwrap().to_bits(),
            (-1.0000000000000002_f64).to_bits()
        );
        archive.close().await.unwrap();
        inspect(&path, version);

        // Even an empty response costs two bytes. A single object fitting
        // the budget is insufficient when its array delimiters do not fit.
        for (after, limit, rows) in [(1, 1, &batch[..1]), (1, 2, &batch[..]), (3, 1, &batch[..0])] {
            let expected = serde_json::to_vec(rows).unwrap();
            for budget in [expected.len() - 1, expected.len()] {
                let mut config = ArchiveConfig::new(&path);
                config.max_response_bytes = budget;
                let archive = Archive::open(config).unwrap();
                let page = archive.events(after, limit).await;
                if budget == expected.len() {
                    assert_eq!(serde_json::to_vec(&page.unwrap()).unwrap(), expected);
                } else {
                    assert!(matches!(page, Err(ori_archive::ArchiveError::QueryBudget)));
                }
                archive.close().await.unwrap();
            }
        }
    }
}
