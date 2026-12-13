//! The independent Python history reader produced the exact-value fingerprints in this fixture.
use super::Server;
use ori_runtime::{archive_location::prepare_destination, lease::check_private_input};
use rusqlite::{Connection, params};
use serde_json::Value;
use sha2::{Digest, Sha256};
use std::{
    fs,
    path::{Path, PathBuf},
};

const CATALOG: &str = include_str!("../../../../radioinspector/history_catalog.sql");
const DAY: &str = include_str!("../../../../radioinspector/history_day.sql");
const FIXTURE: &[u8] = include_bytes!("../../../../contracts/fixtures/cold-original-v1.json");
const BASE: &str = "/api/v1/sessions/cold-session/archive";
const LOCK_PROBE_RECEIPT: &str = "exclusive writer rejected by the held shared lock";
const SWEEP: &str = "kind=sweep&source_id=sweep-precise";
const OBS: &str = "kind=observation&source_id=ar-zero";

fn private_node(directory: &tempfile::TempDir) -> PathBuf {
    // Only resolve our own scratch directory (/var is a symlink on macOS).
    let parent = directory.path();
    #[cfg(unix)]
    let parent = parent.canonicalize().unwrap();
    let root = parent.join("node");
    // On Windows the temp directory may grant access to other users. Have
    // the runtime create a protected, inheritable owner-only DACL before SQLite
    // creates either the catalog or the restored files. Readonly alone cannot do this.
    prepare_destination(&root).expect("create a private local archive node");
    check_private_input(&root, true).expect("private cold-history node");
    root
}

fn mode(path: &Path, bits: u32) {
    let mut permissions = fs::metadata(path).unwrap().permissions();
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        permissions.set_mode(bits);
    }
    #[cfg(not(unix))]
    permissions.set_readonly(bits & 0o200 == 0);
    fs::set_permissions(path, permissions).unwrap();
}

fn decode(s: &str) -> Vec<u8> {
    let (pairs, remainder) = s.as_bytes().as_chunks::<2>();
    assert!(remainder.is_empty());
    pairs
        .iter()
        .map(|c| u8::from_str_radix(std::str::from_utf8(c).unwrap(), 16).unwrap())
        .collect()
}

fn new_catalog(root: &Path) -> Connection {
    let path = root.join("cold-history.sqlite");
    let catalog = Connection::open(&path).unwrap();
    catalog
        .execute_batch(
            "PRAGMA application_id=0x4f524943; PRAGMA user_version=1001; PRAGMA foreign_keys=ON;",
        )
        .unwrap();
    catalog.execute_batch(CATALOG).unwrap();
    mode(&path, 0o600);
    check_private_input(&path, false).expect("private cold-history catalog");
    let local = root.join("cold-restored");
    fs::create_dir(&local).unwrap();
    mode(&local, 0o700);
    check_private_input(&local, true).expect("private restore directory");
    catalog
}

fn add_volume(catalog: &Connection, sha: &str, number: usize) {
    let id = format!("01234567-89ab-4cde-8fab-{number:012x}");
    catalog
        .execute(
            "INSERT INTO volumes VALUES(?,?,?)",
            params![id, format!("Library {number}"), "/never-probe-a-volume"],
        )
        .unwrap();
    catalog
        .execute(
            "INSERT INTO copies VALUES(?,?,?,128,0)",
            params![sha, id, "4".repeat(64)],
        )
        .unwrap();
}

fn add_lineage(root: &Path, catalog: &Connection, index: usize, oversize: bool) -> String {
    let data: Value = serde_json::from_slice(FIXTURE).unwrap();
    let f = |k: &str| data[k].as_str().unwrap();
    let l = |k: &str| data["lineages"][index][k].as_str().unwrap();
    let settings = if oversize {
        format!(
            r#"{{"padding":"{}"}}"#,
            "x".repeat(ori_archive::COLD_SOURCE_BYTE_LIMIT)
        )
    } else {
        f("settings_json").to_owned()
    };
    let sweep_fingerprint = if oversize {
        f("oversize_sweep_fingerprint")
    } else {
        l("sweep_fingerprint")
    };
    let snapshot = format!("{:064x}", index + 1);
    let staging = root.join("cold-restored/stage.sqlite");
    let day = Connection::open(&staging).unwrap();
    // The second copy exercises fingerprinting of UTF-16 database text, including Cyrillic.
    if index == 1 {
        day.execute_batch("PRAGMA encoding='UTF-16be'").unwrap();
    }
    day.execute_batch(
        "PRAGMA application_id=0x4f524948; PRAGMA user_version=1001; PRAGMA foreign_keys=ON;",
    )
    .unwrap();
    day.execute_batch(DAY).unwrap();
    day.execute(
        "INSERT INTO segment_info VALUES(?,?,'final',?,7,12,1,1,1,0)",
        params![f("utc_day"), l("node"), snapshot],
    )
    .unwrap();
    day.execute("INSERT INTO sessions(id) VALUES(?)", [f("session_id")])
        .unwrap();
    for stream in ["rf", "ar"] {
        day.execute(
            "INSERT INTO streams(id,session_id) VALUES(?,?)",
            params![stream, f("session_id")],
        )
        .unwrap();
    }
    day.execute(
        "INSERT INTO sweeps VALUES(?,?,'rf',?,?,?,?,'dBm',?)",
        params![
            f("sweep_id"),
            f("session_id"),
            f("started_at"),
            f("ended_at"),
            f("frequencies_json"),
            l("levels_json"),
            settings
        ],
    )
    .unwrap();
    day.execute(
        "INSERT INTO sweep_ingestion VALUES(1,?,?,'rf')",
        params![f("sweep_id"), f("session_id")],
    )
    .unwrap();
    day.execute("INSERT INTO observations VALUES(?,?,'ar',?,?,100000003,'FM',0.0,'s_meter_count',NULL,NULL,NULL,'{}')",params![f("observation_id"),f("session_id"),f("started_at"),f("ended_at")]).unwrap();
    day.execute(
        "INSERT INTO ori_observation_level_bits VALUES(?,?)",
        params![f("observation_id"), decode(l("level_bits_le"))],
    )
    .unwrap();
    drop(day);
    let bytes = fs::read(&staging).unwrap();
    let sha: String = Sha256::digest(&bytes)
        .iter()
        .map(|b| format!("{b:02x}"))
        .collect();
    let target = root.join("cold-restored").join(format!("{sha}.sqlite"));
    fs::rename(&staging, &target).unwrap();
    mode(&target, 0o400);
    check_private_input(&target, false).expect("private restored day");
    catalog
        .execute("INSERT INTO nodes(name) VALUES(?)", [l("node")])
        .unwrap();
    let node = catalog.last_insert_rowid();
    catalog.execute("INSERT INTO segments(sha256,node,day,snapshot_sha256,coverage,event_watermark,ingestion_watermark,sqlite_bytes,sweep_count,observation_count) VALUES(?,?,?,?,'final',12,1,?,1,1)",
        params![sha,node,f("utc_day"),snapshot,bytes.len() as i64]).unwrap();
    let segment = catalog.last_insert_rowid();
    for (kind, id, stream, digest) in [
        ("sweep", f("sweep_id"), "rf", sweep_fingerprint),
        (
            "observation",
            f("observation_id"),
            "ar",
            l("observation_fingerprint"),
        ),
    ] {
        catalog.execute("INSERT INTO sources(node,kind,source_id,session_id,stream_id,start_us,end_us,fingerprint) VALUES(?,?,?,?,?,?,?,?)",
            params![node,kind,id,f("session_id"),stream,data["start_us"].as_i64(),data["end_us"].as_i64(),decode(digest)]).unwrap();
        catalog
            .execute(
                "INSERT INTO source_segments VALUES(?,?)",
                params![catalog.last_insert_rowid(), segment],
            )
            .unwrap();
    }
    add_volume(catalog, &sha, index);
    catalog
        .execute("INSERT INTO local_restores VALUES(?)", [&sha])
        .unwrap();
    sha
}

async fn get(server: &Server, action: &str, query: &str) -> (u16, Value) {
    server
        .request("GET", &format!("{BASE}/{action}?{query}"), None)
        .await
}

#[tokio::test]
async fn cold_catalog_no_creation_wrong_format_and_reader_lock() {
    let directory = tempfile::tempdir().unwrap();
    let root = &private_node(&directory);
    let server = Server::start(root).await;
    let file = root.join("cold-history.sqlite");
    for _ in 0..2 {
        let (status, reply) = get(&server, "locations", SWEEP).await;
        assert_eq!(status, 200, "{reply}");
        assert_eq!(reply["data"]["status"], "catalog_unavailable");
        assert!(!file.exists());
        assert!(!root.join("cold-restored").exists());
    }
    let db = new_catalog(root);
    db.execute_batch("BEGIN; SELECT COUNT(*) FROM nodes")
        .unwrap();
    let (_, reply) = get(&server, "locations", SWEEP).await;
    assert_eq!(reply["data"]["status"], "catalog_unavailable");
    // A second connection in this process retained its SHARED reader lock.
    let probe = std::process::Command::new(std::env::current_exe().unwrap())
        .args([
            "--exact",
            "cold_history::cold_writer_lock_probe",
            "--nocapture",
        ])
        .env("ORI_COLD_LOCK_FIXTURE", &file)
        .output()
        .unwrap();
    let diagnostic = String::from_utf8_lossy(&probe.stderr);
    assert!(
        probe.status.success() && diagnostic.lines().any(|line| line == LOCK_PROBE_RECEIPT),
        "child lock verification failed: {}\n{diagnostic}",
        String::from_utf8_lossy(&probe.stdout)
    );
    db.execute_batch("ROLLBACK; PRAGMA journal_mode=WAL;")
        .unwrap();
    drop(db);
    for suffix in ["-wal", "-shm", "-journal"] {
        assert!(!root.join(format!("cold-history.sqlite{suffix}")).exists());
    }
    let (_, reply) = get(&server, "locations", SWEEP).await;
    assert_eq!(reply["data"]["status"], "catalog_unavailable");
    for suffix in ["-wal", "-shm", "-journal"] {
        assert!(!root.join(format!("cold-history.sqlite{suffix}")).exists());
    }
    let db = Connection::open(&file).unwrap();
    db.execute_batch("PRAGMA journal_mode=DELETE; PRAGMA application_id=0; PRAGMA user_version=6")
        .unwrap();
    drop(db);
    let (_, reply) = get(&server, "locations", SWEEP).await;
    assert_eq!(reply["data"]["status"], "catalog_unavailable");
    server.stop().await;
}

#[test]
fn cold_writer_lock_probe() {
    let Some(path) = std::env::var_os("ORI_COLD_LOCK_FIXTURE") else {
        return;
    };
    let db = Connection::open(path).unwrap();
    db.busy_timeout(std::time::Duration::from_millis(25))
        .unwrap();
    let error = db.execute_batch("BEGIN EXCLUSIVE").unwrap_err();
    assert_eq!(
        error.sqlite_error_code(),
        Some(rusqlite::ErrorCode::DatabaseBusy)
    );
    eprintln!("{LOCK_PROBE_RECEIPT}");
}

#[tokio::test]
async fn cold_original_exact_verification_and_scope_survive_hot_session_removal() {
    let directory = tempfile::tempdir().unwrap();
    let root = &private_node(&directory);
    let server = Server::start(root).await;
    let catalog = new_catalog(root);
    let sha = add_lineage(root, &catalog, 0, false);
    let path = root.join("cold-restored").join(format!("{sha}.sqlite"));
    let raw = format!("{SWEEP}&segment_sha256={sha}");
    assert_eq!(
        server
            .request("GET", "/api/v1/sessions/cold-session", None)
            .await
            .0,
        404
    );
    let (status, found) = get(&server, "locations", SWEEP).await;
    assert_eq!(status, 200, "{found}");
    assert_eq!(found["data"]["status"], "located", "{found}");
    assert_eq!(found["data"]["truncated"], false);
    assert_eq!(found["data"]["restored_copy_status"], "registered");
    let place = &found["data"]["locations"][0];
    assert_eq!(place["volume_label"], "Library 0");
    assert_eq!(place["utc_day"], "2026-11-10");
    assert_eq!(place["sha256"], sha);
    assert!(!found.to_string().contains("never-probe"));
    let (status, reply) = get(&server, "original", &raw).await;
    assert_eq!(status, 200, "{reply}");
    assert_eq!(
        reply["data"]["levels"][0].as_f64().unwrap().to_bits(),
        (-0.0f64).to_bits()
    );
    assert_eq!(
        reply["data"]["levels"][1].as_f64().unwrap().to_bits(),
        (-91.12345678901234f64).to_bits()
    );
    assert_eq!(reply["data"]["frequencies_hz"][1], 100000003);
    assert_eq!(reply["data"]["level_unit"], "dBm");
    assert_eq!(reply["data"]["settings"]["label"], "приём");
    assert_eq!(
        reply["data"]["interval"]["ended_at"],
        "2026-11-10T20:04:06.987654Z"
    );
    let (status, obs) = get(&server, "original", &format!("{OBS}&segment_sha256={sha}")).await;
    assert_eq!(status, 200, "{obs}");
    assert_eq!(
        obs["data"]["level"].as_f64().unwrap().to_bits(),
        (-0.0f64).to_bits()
    );
    assert_eq!(obs["data"]["level_unit"], "s_meter_count");
    assert_eq!(obs["data"]["frequency_hz"], 100000003);
    assert_eq!(
        get(&server, "original", &format!("{raw}&node=elsewhere"))
            .await
            .0,
        404
    );
    assert_eq!(
        get(
            &server,
            "original",
            &format!("{SWEEP}&segment_sha256=../sessions.sqlite3")
        )
        .await
        .0,
        400
    );
    assert_eq!(
        get(&server, "locations", &format!("{SWEEP}&mount=abc"))
            .await
            .0,
        400
    );
    assert_eq!(
        get(&server, "original", &raw.replace("sweep-precise", "wrong"))
            .await
            .0,
        404
    );
    let (_, other) = server
        .request(
            "GET",
            "/api/v1/sessions/other/archive/locations?kind=sweep&source_id=sweep-precise",
            None,
        )
        .await;
    assert_eq!(other["data"]["status"], "not_found");
    // A v1 catalog may predate restore registration and the covering fingerprint index.
    catalog
        .execute_batch("DROP TABLE local_restores; DROP INDEX by_original_fingerprint")
        .unwrap();
    let (_, old) = get(&server, "locations", SWEEP).await;
    assert_eq!(old["data"]["status"], "located");
    assert_eq!(old["data"]["restored_copy_status"], "untracked");
    assert_eq!(get(&server, "original", &raw).await.0, 404);
    catalog
        .execute_batch("CREATE TABLE local_restores(segment TEXT PRIMARY KEY)")
        .unwrap();
    catalog
        .execute("INSERT INTO local_restores VALUES(?)", [&sha])
        .unwrap();
    // An ordinary importer can append while the HTTP reader sees the prior snapshot.
    catalog
        .execute_batch("BEGIN IMMEDIATE; INSERT INTO nodes(name) VALUES ('pending writer')")
        .unwrap();
    assert!(root.join("cold-history.sqlite-journal").exists());
    assert_eq!(
        get(&server, "locations", SWEEP).await.1["data"]["status"],
        "located"
    );
    catalog.execute_batch("ROLLBACK").unwrap();
    mode(&path, 0o600);
    assert_eq!(get(&server, "original", &raw).await.0, 404);
    let tampered = Connection::open(&path).unwrap();
    tampered
        .execute(
            "UPDATE sweeps SET levels_json=replace(levels_json,'123456','223456')",
            [],
        )
        .unwrap();
    drop(tampered);
    mode(&path, 0o400);
    let (status, error) = get(&server, "original", &raw).await;
    assert_eq!(status, 409, "{error}");
    assert_eq!(error["error"]["code"], "restored_original_mismatch");
    let link = root.join("second-link");
    fs::hard_link(&path, &link).unwrap();
    let (_, r) = get(&server, "locations", SWEEP).await;
    assert_eq!(r["data"]["restored_copy_status"], "untracked");
    assert_eq!(get(&server, "original", &raw).await.0, 404);
    #[cfg(unix)]
    {
        fs::remove_file(&path).unwrap();
        std::os::unix::fs::symlink(&link, &path).unwrap();
        assert_eq!(get(&server, "original", &raw).await.0, 404);
    }
    server.stop().await;
}

#[tokio::test]
async fn cold_conflicting_lineages_beyond_location_limit_require_explicit_selection() {
    let directory = tempfile::tempdir().unwrap();
    let root = &private_node(&directory);
    let server = Server::start(root).await;
    let catalog = new_catalog(root);
    let north = add_lineage(root, &catalog, 0, false);
    for n in 2..22 {
        add_volume(&catalog, &north, n);
    }
    let south = add_lineage(root, &catalog, 1, false);
    for query in [SWEEP, OBS] {
        let (status, reply) = get(&server, "locations", query).await;
        assert_eq!(status, 200, "{reply}");
        let found = &reply["data"];
        assert_eq!(found["status"], "ambiguous_source");
        assert_eq!(found["truncated"], true);
        let places = found["locations"].as_array().unwrap();
        assert_eq!(places.len(), 16);
        assert_eq!(places[0]["node"], "north");
        assert_eq!(places[1]["node"], "south");
        assert!(places.iter().all(|p| p["restored_registered"] == true));
        for (sha, lineage) in [(&north, "north"), (&south, "south")] {
            let raw = format!("{query}&segment_sha256={sha}");
            let (status, denial) = get(&server, "original", &raw).await;
            assert_eq!(status, 409, "{denial}");
            assert_eq!(denial["error"]["code"], "ambiguous_archived_source");
            let (status, open) = get(&server, "original", &format!("{raw}&node={lineage}")).await;
            assert_eq!(status, 200, "{open}");
            if query == OBS {
                let expected = if lineage == "north" { -0.0f64 } else { 0.0f64 };
                assert_eq!(
                    open["data"]["level"].as_f64().unwrap().to_bits(),
                    expected.to_bits()
                );
            } else {
                let expected = if lineage == "north" {
                    -91.12345678901234f64
                } else {
                    -91.12345678901235f64
                };
                assert_eq!(
                    open["data"]["levels"][1].as_f64().unwrap().to_bits(),
                    expected.to_bits()
                );
            }
        }
        assert_eq!(
            get(
                &server,
                "original",
                &format!("{query}&segment_sha256={north}&node=south")
            )
            .await
            .0,
            404
        );
    }
    server.stop().await;
}

#[tokio::test]
async fn cold_oversize_original_is_explicit_and_other_originals_are_available() {
    let directory = tempfile::tempdir().unwrap();
    let root = &private_node(&directory);
    let server = Server::start(root).await;
    let catalog = new_catalog(root);
    let sha = add_lineage(root, &catalog, 0, true);
    let (status, reply) = get(
        &server,
        "original",
        &format!("{SWEEP}&segment_sha256={sha}"),
    )
    .await;
    assert_eq!(status, 413, "{reply}");
    assert_eq!(reply["error"]["code"], "restored_original_too_large");
    assert_eq!(
        get(&server, "original", &format!("{OBS}&segment_sha256={sha}"))
            .await
            .0,
        200
    );
    server.stop().await;
}
