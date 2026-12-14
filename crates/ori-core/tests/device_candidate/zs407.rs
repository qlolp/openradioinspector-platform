//! A synthetic serial peer exercises the live worker, archive and event journal.
//! No serial port, hardware or prerecorded measurements are used.
use super::*;
use ori_contracts::DeviceStream;
use ori_core::devices::{BoxTransport, DeviceFuture, DeviceResult, TransportFactory};
use ori_instruments::ZS407_RECEIVE_PROFILE;
use std::fmt::Write as _;
use std::sync::atomic::{AtomicUsize, Ordering};
use tokio::io::{AsyncBufReadExt, AsyncWriteExt, BufReader};

const UNIT: &str = "SYNTHETIC-PRIVATE-UNIT";
const DETAIL: &str = "fixture private information";

#[derive(Default)]
struct Peer(AtomicUsize);

impl TransportFactory for Peer {
    fn identity(&self, _: &DeviceStream) -> DeviceResult<String> {
        Ok("owned-zs407-duplex".into())
    }

    fn open<'a>(&'a self, _: &'a DeviceStream) -> DeviceFuture<'a, BoxTransport> {
        Box::pin(async move {
            self.0.fetch_add(1, Ordering::AcqRel);
            let (host, device) = tokio::io::duplex(8192);
            tokio::spawn(async move {
                let mut peer = BufReader::new(device);
                let mut pass = 0;
                let mut command = Vec::new();
                while let Ok(n) = peer.read_until(b'\r', &mut command).await {
                    if n == 0 {
                        break;
                    }
                    let cmd = std::str::from_utf8(&command).unwrap().trim_end();
                    let body = match cmd {
                        "info" => format!("tinySA ULTRA+ ZS407\r\n{DETAIL}\r\n"),
                        "version" => {
                            "tinySA4_v1.4-217-gc5dd31f\r\nHW Version:V0.5.4 max2871\r\n".into()
                        }
                        "deviceid" => format!("{UNIT}\r\n"),
                        "output off" | "mode input" | "lna off" | "attenuate auto" | "rbw 30"
                        | "calc off" | "ultra off" => String::new(),
                        "scan 88M 108M 201 3" => {
                            pass += 1;
                            let mut rows = String::new();
                            for i in 0..201 {
                                // Learn a steady 100 MHz carrier, add a second signal at
                                // 94 MHz, then lose and recover the original carrier.
                                let level = match i {
                                    60 if (5..=7).contains(&pass) => -70,
                                    120 if !(8..=10).contains(&pass) => -50,
                                    _ => -100,
                                };
                                write!(rows, "{} {level}\r\n", 88_000_000 + i * 100_000).unwrap();
                            }
                            rows
                        }
                        other => panic!("unexpected ZS407 command: {other}"),
                    };
                    let response = format!("{cmd}\r\n{body}ch> ");
                    if peer.get_mut().write_all(response.as_bytes()).await.is_err() {
                        break;
                    }
                    command.clear();
                }
            });
            Ok(Box::new(host) as BoxTransport)
        })
    }
}

fn stream(id: &str) -> Value {
    json!({"id":id,"device":"tinySA ULTRA+ ZS407","role":"spectrum_analyzer","level_unit":"dBm",
        "port":"owned-zs407","settings":{
            "adapter":"tinysa-serial","receive_profile":ZS407_RECEIVE_PROFILE,"period_s":0.05,
            "zs407_survey":{"start_hz":88_000_000,"stop_hz":108_000_000,"step_hz":100_000,
                           "rbw_hz":30_000,"ultra":false,"learn":4,"margin_db":15}
        }
    })
}

async fn start(server: &Server, id: &str, stream: Value) -> (u16, Value) {
    setup(
        server,
        json!({"id":id,"name":"ZS407 guard","streams":[stream]}),
    )
    .await;
    server
        .request(
            "POST",
            &format!("/api/v1/sessions/{id}/streams/{id}/start"),
            Some(&json!({})),
        )
        .await
}

fn assert_redacted(value: &Value) {
    let encoded = value.to_string();
    for private in [UNIT, DETAIL, "\"deviceid\""] {
        assert!(
            !encoded.contains(private),
            "private device information leaked"
        );
    }
}

#[tokio::test]
async fn guard_archives_learning_events_and_redacted_history() {
    let directory = tempfile::tempdir().unwrap();
    let mut config = CoreConfig::live(directory.path());
    let peer = Arc::new(Peer::default());
    config.devices.transport = Some(peer.clone());
    let server = Server::start(config).await;
    let (status, response) = start(&server, "guard", stream("guard")).await;
    assert_eq!(status, 200, "{response}");
    assert_redacted(&response);
    let history = tokio::time::timeout(Duration::from_secs(5), async {
        loop {
            let (status, history) = server
                .request("GET", "/api/v1/events/history?limit=100", None)
                .await;
            assert_eq!(status, 200);
            let events = history["data"].as_array().unwrap();
            if events
                .iter()
                .any(|e| e["event_type"] == "zs407.guard" && e["payload"]["pass"] == 11)
            {
                break history;
            }
            tokio::time::sleep(Duration::from_millis(25)).await;
        }
    })
    .await
    .expect("missing ZS407 recovery event after eleven passes");
    let (status, archive) = server
        .request(
            "GET",
            "/api/v1/sessions/guard/sweeps?stream_id=guard&limit=100",
            None,
        )
        .await;
    assert_eq!(status, 200);
    server.stop().await;
    assert_eq!(peer.0.load(Ordering::Acquire), 1);
    assert_redacted(&archive);
    assert_redacted(&history);
    let journal: Vec<_> = history["data"]
        .as_array()
        .unwrap()
        .iter()
        .filter(|e| e["event_type"] == "zs407.guard")
        .collect();
    assert_eq!(journal.len(), 5);
    let mut rows: Vec<_> = archive["data"].as_array().unwrap().iter().collect();
    rows.sort_by_key(|row| row["settings"]["scan_pass"].as_u64().unwrap());
    assert!(rows.len() >= 11);
    let mut count = 0;
    for (index, row) in rows.iter().take(11).enumerate() {
        let pass = index + 1;
        let s = &row["settings"];
        assert_eq!(s["receive_profile"], ZS407_RECEIVE_PROFILE);
        assert_eq!(s["device_identity"]["info"], "tinySA ULTRA+ ZS407");
        assert_eq!(s["scan_index"], 0);
        assert_eq!(s["scan_total"], 1);
        assert_eq!(s["scan_pass"], pass);
        assert_eq!(row["frequencies_hz"][60], 94_000_000);
        assert_eq!(row["frequencies_hz"][120], 100_000_000);
        let guard = &s["field_guard"];
        assert!(guard.get("state").is_none());
        assert_eq!(guard["version"], 1);
        assert_eq!(guard["learn"], 4);
        assert_eq!(guard["margin_db"].as_f64(), Some(15.));
        assert_eq!(guard["completed"], pass.min(4));
        assert_eq!(guard["armed"], pass >= 4);
        let thresholds = guard["thresholds_dbm"].as_array().unwrap();
        if pass < 4 {
            assert!(thresholds.is_empty());
        } else {
            assert_eq!(thresholds.len(), 201);
            assert_eq!(thresholds[60].as_f64(), Some(-85.));
            assert_eq!(thresholds[120].as_f64(), Some(-35.));
        }
        let expected = match pass {
            5 => Some(("new", 94_000_000)),
            7 => Some(("persistent", 94_000_000)),
            8 => Some(("ended", 94_000_000)),
            10 => Some(("gone", 100_000_000)),
            11 => Some(("returned", 100_000_000)),
            _ => None,
        };
        let events = guard["events"].as_array().unwrap();
        if let Some((kind, hz)) = expected {
            count += 1;
            assert_eq!(events.len(), 1);
            assert_eq!(events[0]["kind"], kind);
            assert_eq!(events[0]["hz"], hz);
            let entry = journal
                .iter()
                .find(|e| e["payload"]["pass"] == pass)
                .unwrap();
            assert_eq!(entry["session_id"], "guard");
            assert!(row["id"].is_string() && row["interval"]["ended_at"].is_string());
            assert_eq!(
                entry["payload"],
                json!({
                    "stream_id":"guard","sweep_id":row["id"],"ended_at":row["interval"]["ended_at"],
                    "pass":pass,"window":1,"events":events
                })
            );
        } else {
            assert!(events.is_empty());
        }
        assert_eq!(guard["count"], count);
    }
}

#[tokio::test]
async fn ambiguous_guard_settings_fail_before_open() {
    let directory = tempfile::tempdir().unwrap();
    let mut config = CoreConfig::live(directory.path());
    let peer = Arc::new(Peer::default());
    config.devices.transport = Some(peer.clone());
    let server = Server::start(config).await;
    for (i, (key, value)) in [
        ("start_hz", json!(88_000_000)),
        ("stop_hz", json!(108_000_000)),
        ("points", json!(201)),
        ("rbw_hz", json!(30_000)),
        ("scan_plan", json!({})),
        ("monitoring_instrument_context", json!({})),
        ("receive_profile", json!(ori_instruments::RECEIVE_PROFILE)),
    ]
    .into_iter()
    .enumerate()
    {
        let id = format!("invalid{i}");
        let mut invalid = stream(&id);
        invalid["settings"][key] = value;
        let (status, error) = start(&server, &id, invalid).await;
        assert_eq!(status, 400, "{key}: {error}");
        assert_eq!(peer.0.load(Ordering::Acquire), 0);
    }
    server.stop().await;
}

fn monitored(id: &str, reuse: bool) -> Value {
    let mut source = stream(id);
    source["settings"]["zs407_monitor"] = json!({
        "version":1,"reference":"11111111-2222-4333-8444-555555555555",
        "reuse":reuse,"site":"Test room",
        "rules":[{"name":"Ceiling","kind":"immediate","start_hz":99_900_000,"stop_hz":100_100_000,"limit_dbm":-60.}]
    });
    source
}

#[tokio::test]
async fn site_guard_reopens_frozen_reference_after_restart_and_keeps_evidence_private() {
    let directory = tempfile::tempdir().unwrap();
    let peer = Arc::new(Peer::default());
    for (id, reuse) in [("learn", false), ("revisit", true)] {
        let mut config = CoreConfig::live(directory.path());
        config.devices.transport = Some(peer.clone());
        let server = Server::start(config).await;
        if reuse {
            let mut mismatch = monitored("other", true);
            mismatch["settings"]["zs407_monitor"]["site"] = json!("Not the same room");
            assert_eq!(start(&server, "other", mismatch).await.0, 400);
            assert_eq!(
                start(&server, "replace", monitored("replace", false))
                    .await
                    .0,
                400
            );
            assert_eq!(peer.0.load(Ordering::Acquire), 1);
        }
        let (status, _) = start(&server, id, monitored(id, reuse)).await;
        assert_eq!(status, 200);
        let history = tokio::time::timeout(Duration::from_secs(10), async {
            loop {
                let (status, page) = server
                    .request("GET", "/api/v1/events/history?limit=200", None)
                    .await;
                assert_eq!(status, 200);
                if page["data"].as_array().unwrap().iter().any(|e| {
                    e["session_id"] == id
                        && e["event_type"] == "zs407.smart"
                        && e["payload"]["pass"] == 12
                }) {
                    break page;
                }
                tokio::time::sleep(Duration::from_millis(45)).await;
            }
        })
        .await
        .expect("missing two-visit return in smart history");
        let (status, archive) = server
            .request(
                "GET",
                &format!("/api/v1/sessions/{id}/sweeps?stream_id={id}&limit=100"),
                None,
            )
            .await;
        assert_eq!(status, 200);
        assert_redacted(&archive);
        assert_redacted(&history);
        server.stop().await;
        let mut found = Vec::new();
        let mut journal = 0;
        let mut rows = archive["data"].as_array().unwrap().clone();
        rows.sort_by_key(|row| row["settings"]["sequence"].as_u64());
        for row in rows.iter().take(12) {
            let s = &row["settings"];
            let g = &s["smart_guard"];
            let pass = s["scan_pass"].as_u64().unwrap();
            let goal = if reuse { 3 } else { 4 };
            assert_eq!(g["site"], "Test room");
            assert_eq!(g["required"], goal);
            assert_eq!(g["completed"], goal.min(pass));
            assert_eq!(
                g["phase"],
                if pass >= goal {
                    "armed"
                } else if reuse {
                    "checking"
                } else {
                    "learning"
                }
            );
            assert_eq!(
                g["reference_dbm"].as_array().unwrap().len(),
                if pass >= goal || reuse { 201 } else { 0 }
            );
            assert!(g.get("state").is_none());
            let events = g["events"].as_array().unwrap();
            if !events.is_empty() {
                journal += 1;
                assert!(
                    history["data"]
                        .as_array()
                        .unwrap()
                        .iter()
                        .any(|e| e["event_type"] == "zs407.smart"
                            && e["payload"]["sweep_id"] == row["id"]
                            && e["payload"]["events"] == g["events"])
                );
            }
            for event in events {
                found.push((
                    pass,
                    event["kind"].as_str().unwrap(),
                    event["sound"].as_bool().unwrap(),
                ));
            }
        }
        assert!(journal >= 6);
        for expected in [
            (1, "rule", true),
            (5, "new", false),
            (6, "repeat", false),
            (7, "persistent", true),
            (10, "gone", true),
            (12, "returned", false),
        ] {
            assert!(found.contains(&expected), "{expected:?}: {found:?}");
        }
        assert_eq!(found.iter().filter(|e| e.1 == "rule").count(), 2);
    }
}

#[tokio::test]
async fn site_invalid_target_grid_and_missing_reference_do_not_open_usb() {
    let directory = tempfile::tempdir().unwrap();
    let mut config = CoreConfig::live(directory.path());
    let peer = Arc::new(Peer::default());
    config.devices.transport = Some(peer.clone());
    let server = Server::start(config).await;
    for (i, bad) in [
        json!({"priority_hz":90_000_000}),
        json!({"reference":"invalid"}),
        json!({"reuse":true}),
        json!({"version":2}),
        json!({"rules":[{"name":"No sampled points",
        "kind":"immediate","start_hz":88_001_000,"stop_hz":88_012_000,"limit_dbm":-60.}]}),
    ]
    .into_iter()
    .enumerate()
    {
        let id = format!("invalid{i}");
        let mut source = monitored(&id, false);
        source["settings"]["zs407_monitor"]
            .as_object_mut()
            .unwrap()
            .extend(bad.as_object().unwrap().clone());
        assert_eq!(start(&server, &id, source).await.0, 400);
    }
    assert_eq!(peer.0.load(Ordering::Acquire), 0);
    server.stop().await;
}
