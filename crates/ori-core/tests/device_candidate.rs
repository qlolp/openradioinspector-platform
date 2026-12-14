//! Owned localhost / duplex fixtures only. No physical device is opened.
use ori_contracts::{parse_json_value, to_json_vec};
use ori_core::{Core, CoreConfig};
use serde_json::{Value, json};
use std::{sync::Arc, time::Duration};
use tokio::{net::TcpListener, task::JoinHandle};

#[path = "device_candidate/rf_explorer.rs"]
mod rf_explorer;
#[cfg(unix)]
#[path = "device_candidate/rf_explorer_analysis.rs"]
mod rf_explorer_analysis;
#[path = "device_candidate/zs407.rs"]
mod zs407;

struct Server {
    core: Arc<Core>,
    url: String,
    task: JoinHandle<ori_core::Result<()>>,
}
impl Server {
    async fn start(config: CoreConfig) -> Self {
        let core = Core::open(config).await.unwrap();
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let url = format!("http://{}", listener.local_addr().unwrap());
        let owned = core.clone();
        let task = tokio::spawn(async move { owned.serve(listener).await });
        Self { core, url, task }
    }
    async fn request(&self, method: &str, path: &str, body: Option<&Value>) -> (u16, Value) {
        let mut request =
            reqwest::Client::new().request(method.parse().unwrap(), format!("{}{path}", self.url));
        if let Some(body) = body {
            request = request
                .header("Content-Type", "application/json")
                .body(to_json_vec(body).unwrap());
        }
        let response = request.send().await.unwrap();
        let status = response.status().as_u16();
        (
            status,
            parse_json_value(&response.bytes().await.unwrap(), 16 * 1024 * 1024).unwrap(),
        )
    }
    async fn stop(self) {
        self.core.request_shutdown();
        tokio::time::timeout(Duration::from_secs(5), self.task)
            .await
            .unwrap()
            .unwrap()
            .unwrap();
    }
}
fn fixture(id: &str) -> Value {
    json!({"id":id,"name":"owned worker fixture","streams":[
        {"id":"analyzer","device":"Synthetic tinySA","role":"spectrum_analyzer","level_unit":"dBm","settings":{"adapter":"tinysa-sim","start_hz":100,"stop_hz":110,"points":3,"noise_sigma_db":0,"emitters":[],"period_s":0.01}},
        {"id":"receiver","device":"Synthetic AR-DV1","role":"receiver","level_unit":"s_meter_count","settings":{"adapter":"ardv1-sim","period_s":0.01}}
    ]})
}
async fn setup(server: &Server, value: Value) {
    let id = value["id"].as_str().unwrap().to_owned();
    assert_eq!(
        server
            .request("POST", "/api/v1/sessions", Some(&value))
            .await
            .0,
        201
    );
    assert_eq!(
        server
            .request(
                "POST",
                &format!("/api/v1/sessions/{id}/start"),
                Some(&json!({}))
            )
            .await
            .0,
        200
    );
}
async fn wait_measurements(server: &Server, id: &str, stream: &str) -> Value {
    tokio::time::timeout(Duration::from_secs(3), async {
        loop {
            let (status, result) = server
                .request("GET", &format!("/api/v1/sessions/{id}/workers"), None)
                .await;
            assert_eq!(status, 200, "{result}");
            if let Some(worker) =
                result["data"].as_array().unwrap().iter().find(|w| {
                    w["stream_id"] == stream && w["measurements"].as_u64().unwrap_or(0) > 0
                })
            {
                return worker.clone();
            }
            tokio::task::yield_now().await;
        }
    })
    .await
    .unwrap()
}

#[tokio::test]
async fn explicit_simulators_commit_raw_measurements_and_tune_before_acknowledgement() {
    let directory = tempfile::tempdir().unwrap();
    let server = Server::start(CoreConfig::replay(directory.path())).await;
    setup(&server, fixture("workers")).await;
    let (status, idle) = server
        .request("GET", "/api/v1/sessions/workers/workers", None)
        .await;
    assert_eq!(status, 200, "{idle}");
    assert!(
        idle["data"]
            .as_array()
            .unwrap()
            .iter()
            .all(|w| w["alive"] == false)
    );
    let (status, running) = server
        .request(
            "POST",
            "/api/v1/sessions/workers/workers/start",
            Some(&json!({})),
        )
        .await;
    assert_eq!(status, 200, "{running}");
    assert!(
        running["data"]
            .as_array()
            .unwrap()
            .iter()
            .all(|w| w["alive"] == true)
    );
    wait_measurements(&server, "workers", "analyzer").await;
    wait_measurements(&server, "workers", "receiver").await;
    let (_, sweeps) = server
        .request(
            "GET",
            "/api/v1/sessions/workers/sweeps?stream_id=analyzer&limit=1",
            None,
        )
        .await;
    assert_eq!(sweeps["data"][0]["frequencies_hz"], json!([100, 105, 110]));
    assert_eq!(sweeps["data"][0]["levels"], json!([-100.0, -100.0, -100.0]));
    assert_eq!(sweeps["data"][0]["settings"]["generator_output"], "off");
    let (status, tuned) = server
        .request(
            "POST",
            "/api/v1/sessions/workers/streams/receiver/tune",
            Some(&json!({"frequency_hz":145_600_000,"mode":"DMR"})),
        )
        .await;
    assert_eq!(status, 200, "{tuned}");
    assert_eq!(tuned["data"]["tuned"]["frequency_hz"], 145_600_000);
    assert_eq!(tuned["data"]["worker"]["current"]["mode"], "DMR");
    let (_, events) = server
        .request("GET", "/api/v1/events/history?limit=100", None)
        .await;
    assert!(
        events["data"]
            .as_array()
            .unwrap()
            .iter()
            .any(|event| event["event_type"] == "device.tuned")
    );
    let (status, stopped) = server
        .request("POST", "/api/v1/sessions/workers/stop", Some(&json!({})))
        .await;
    assert_eq!(status, 200, "{stopped}");
    let (_, workers) = server
        .request("GET", "/api/v1/sessions/workers/workers", None)
        .await;
    assert!(
        workers["data"]
            .as_array()
            .unwrap()
            .iter()
            .all(|w| w["alive"] == false)
    );
    let (_, before) = server
        .request("GET", "/api/v1/events/history?limit=100", None)
        .await;
    tokio::time::sleep(Duration::from_millis(30)).await;
    let (_, after) = server
        .request("GET", "/api/v1/events/history?limit=100", None)
        .await;
    assert_eq!(
        before, after,
        "no owner may append after session-stop acknowledgement"
    );
    server.stop().await;
}

#[tokio::test]
async fn implicit_or_disabled_physical_adapters_never_open_at_session_start() {
    let directory = tempfile::tempdir().unwrap();
    let server = Server::start(CoreConfig::replay(directory.path())).await;
    let mut value = fixture("disabled");
    value["streams"][0]["settings"]["adapter"] = json!("tinysa-serial");
    value["streams"][0]["port"] = json!("/never-open-this-owned-test-name");
    setup(&server, value).await;
    let (status, result) = server
        .request(
            "POST",
            "/api/v1/sessions/disabled/streams/analyzer/start",
            Some(&json!({})),
        )
        .await;
    assert_eq!(status, 400, "{result}");
    assert_eq!(result["error"]["code"], "unsupported_adapter");
    let (status, workers) = server
        .request("GET", "/api/v1/sessions/disabled/workers", None)
        .await;
    assert_eq!(status, 200);
    assert!(
        workers["data"]
            .as_array()
            .unwrap()
            .iter()
            .all(|worker| worker["alive"] == false)
    );
    server.stop().await;
}

#[tokio::test]
async fn explicit_recovery_requires_a_drained_worker_and_restarts_only_that_stream() {
    let directory = tempfile::tempdir().unwrap();
    let server = Server::start(CoreConfig::replay(directory.path())).await;
    setup(&server, fixture("rc")).await;
    let (_, caps) = server.request("GET", "/api/v1/capabilities", None).await;
    assert_eq!(caps["data"]["features"]["explicit_stream_recovery"], true);
    let path = "/api/v1/sessions/rc/streams/analyzer/recover";
    let empty = json!({});
    for (session, stream, status, code, message) in [
        (
            "missing",
            "unknown",
            404,
            "session_not_found",
            "Сеанс не найден: missing",
        ),
        (
            "rc",
            "unknown",
            400,
            "worker_error",
            "Поток не принадлежит сеансу: unknown",
        ),
        (
            "rc",
            "analyzer",
            400,
            "worker_error",
            "Нет остановленного исполнителя для восстановления",
        ),
    ] {
        let route = format!("/api/v1/sessions/{session}/streams/{stream}/recover");
        let (actual, body) = server.request("POST", &route, Some(&empty)).await;
        assert_eq!(actual, status, "{body}");
        assert_eq!(body["error"]["code"], code);
        assert_eq!(body["error"]["message"], message);
    }
    for invalid in [
        json!({"mode":"force"}),
        json!({"control_owner":"owner"}),
        json!([]),
    ] {
        assert_eq!(server.request("POST", path, Some(&invalid)).await.0, 400);
    }
    assert_eq!(
        server
            .request("POST", "/api/v1/sessions/rc/workers/start", Some(&empty))
            .await
            .0,
        200
    );
    wait_measurements(&server, "rc", "analyzer").await;
    let sibling = wait_measurements(&server, "rc", "receiver").await;
    assert_eq!(
        server.request("POST", path, Some(&empty)).await.1["error"]["code"],
        "worker_error"
    );
    assert_eq!(
        server
            .request(
                "POST",
                "/api/v1/sessions/rc/streams/analyzer/stop",
                Some(&empty)
            )
            .await
            .0,
        200
    );
    let sweeps = "/api/v1/sessions/rc/sweeps?stream_id=analyzer&limit=1";
    let (status, before) = server.request("GET", sweeps, None).await;
    assert_eq!(status, 200, "{before}");
    let original_id = before["data"][0]["id"].as_str().unwrap();
    let (a, b) = tokio::join!(
        server.request("POST", path, Some(&empty)),
        server.request("POST", path, Some(&empty))
    );
    assert_ne!(a.0 == 200, b.0 == 200, "{a:?} {b:?}");
    let started = if a.0 == 200 { a.1 } else { b.1 };
    assert_eq!(
        started["data"]["recovery"],
        json!({"requires_new_measurement":true,"watch_resumed":false})
    );
    assert_eq!(started["data"]["alive"], true);
    wait_measurements(&server, "rc", "analyzer").await;
    let (status, after_restart) = server.request("GET", sweeps, None).await;
    assert_eq!(status, 200, "{after_restart}");
    let fresh = &after_restart["data"][0];
    assert_ne!(fresh["id"].as_str().unwrap(), original_id);
    assert_eq!(fresh["session_id"], "rc");
    assert_eq!(fresh["stream_id"], "analyzer");
    assert!(
        fresh["interval"]["started_at"].as_str().unwrap()
            >= started["data"]["started_at"].as_str().unwrap()
    );
    assert_eq!(fresh["level_unit"], "dBm");
    assert_eq!(fresh["frequencies_hz"], json!([100, 105, 110]));
    assert_eq!(fresh["levels"], json!([-100.0, -100.0, -100.0]));
    let after = wait_measurements(&server, "rc", "receiver").await;
    assert_eq!(sibling["started_at"], after["started_at"]);
    assert!(after["alive"].as_bool().unwrap());
    let (status, stopped) = server
        .request("POST", "/api/v1/sessions/rc/stop", Some(&empty))
        .await;
    assert_eq!(status, 200, "{stopped}");
    let (status, denied) = server.request("POST", path, Some(&empty)).await;
    assert_eq!(status, 400, "{denied}");
    assert_eq!(
        denied["error"]["message"],
        "Сначала запустите сеанс мониторинга"
    );
    server.stop().await;
}

#[tokio::test]
async fn global_workers_summary_enforces_1000_session_bound_distinct_from_queue_overload() {
    let directory = tempfile::tempdir().unwrap();
    // Bootstrap the canonical SQLite schema through Core once, then seed 1000
    // synthetic sessions in one transaction so the boundary test stays fast.
    Server::start(CoreConfig::replay(directory.path()))
        .await
        .stop()
        .await;

    {
        let mut conn =
            rusqlite::Connection::open(directory.path().join("sessions.sqlite3")).unwrap();
        let tx = conn.transaction().unwrap();
        let mut insert_session = tx
            .prepare(
                "INSERT INTO sessions(id, contract_version, name, state, created_at, started_at, ended_at, metadata_json)
                 VALUES(?1, 1, ?2, 'draft', ?3, NULL, NULL, '{}')",
            )
            .unwrap();
        let mut insert_stream = tx
            .prepare(
                "INSERT INTO streams(id, session_id, device, role, level_unit, label, port, model, serial_number, firmware, state, capabilities_json, settings_json)
                 VALUES(?1, ?2, 'Synthetic tinySA', 'spectrum_analyzer', 'dBm', 'analyzer', NULL, NULL, NULL, NULL, 'idle', '[]', ?3)",
            )
            .unwrap();
        let settings = r#"{"adapter":"tinysa-sim","start_hz":100,"stop_hz":110,"points":3,"noise_sigma_db":0,"emitters":[],"period_s":0.01}"#;
        for index in 0..1000usize {
            let sid = format!("s-{index:04}");
            let stream_id = format!("st-{index:04}");
            let created_at = format!("2026-11-11T00:{:02}:{:02}.000000Z", index / 60, index % 60);
            insert_session
                .execute(rusqlite::params![
                    sid,
                    format!("Seeded {index}"),
                    created_at
                ])
                .unwrap();
            insert_stream
                .execute(rusqlite::params![stream_id, sid, settings])
                .unwrap();
        }
        drop(insert_stream);
        drop(insert_session);
        tx.commit().unwrap();
    }

    let mut config = CoreConfig::replay(directory.path());
    config.devices.max_workers = 1;
    let server = Server::start(config).await;

    // Boundary: exactly 1000 sessions still returns the legacy 200 array shape.
    let (status, at_limit) = server.request("GET", "/api/v1/workers", None).await;
    assert_eq!(status, 200, "{at_limit}");
    assert_eq!(at_limit["data"].as_array().unwrap().len(), 1000);
    let (status, counts) = server.request("GET", "/api/v1/workers/counts", None).await;
    assert_eq!(status, 200, "{counts}");
    assert_eq!(counts["data"]["sessions"], json!(1000));
    assert_eq!(counts["data"]["workers"], json!(0));

    // 1001st session exceeds the bounded global summary page.
    let mut last = fixture("s-1000");
    last["streams"][0]["id"] = json!("st-1000-a");
    last["streams"][1]["id"] = json!("st-1000-r");
    setup(&server, last).await;

    let (status, overflow) = server.request("GET", "/api/v1/workers", None).await;
    assert_eq!(status, 413, "{overflow}");
    assert_eq!(overflow["error"]["code"], "worker_summary_limit_exceeded");
    assert!(
        overflow["error"]["message"]
            .as_str()
            .unwrap()
            .contains("/api/v1/sessions/{id}/workers"),
        "{overflow}"
    );
    assert_ne!(overflow["error"]["code"], "device_queue_full");

    // The bounded aggregate stays available beyond the summary bound.
    let (status, counts) = server.request("GET", "/api/v1/workers/counts", None).await;
    assert_eq!(status, 200, "{counts}");
    assert_eq!(counts["data"]["sessions"], json!(1001));
    assert_eq!(counts["data"]["workers"], json!(0));
    assert_eq!(counts["data"]["alive"], json!(0));
    assert_eq!(counts["data"]["states"], json!({}));
    let (status, rejected) = server
        .request("GET", "/api/v1/workers/counts?limit=10", None)
        .await;
    assert_eq!(status, 400, "{rejected}");
    assert_eq!(rejected["error"]["code"], "invalid_request");

    // Scoped lookup for the 1001st session remains available and returns its streams.
    let (status, scoped) = server
        .request("GET", "/api/v1/sessions/s-1000/workers", None)
        .await;
    assert_eq!(status, 200, "{scoped}");
    let scoped_ids: Vec<&str> = scoped["data"]
        .as_array()
        .unwrap()
        .iter()
        .filter_map(|w| w["stream_id"].as_str())
        .collect();
    assert_eq!(scoped_ids, vec!["st-1000-a", "st-1000-r"]);

    // Real worker overload still returns 503 device_queue_full, distinct from 413 summary overflow.
    let (status, started) = server
        .request(
            "POST",
            "/api/v1/sessions/s-1000/streams/st-1000-a/start",
            Some(&json!({})),
        )
        .await;
    assert_eq!(status, 200, "{started}");
    let (status, live_counts) = server.request("GET", "/api/v1/workers/counts", None).await;
    assert_eq!(status, 200, "{live_counts}");
    assert_eq!(live_counts["data"]["workers"], json!(1));
    assert_eq!(live_counts["data"]["alive"], json!(1));
    let (status, overloaded) = server
        .request(
            "POST",
            "/api/v1/sessions/s-1000/streams/st-1000-r/start",
            Some(&json!({})),
        )
        .await;
    assert_eq!(status, 503, "{overloaded}");
    assert_eq!(overloaded["error"]["code"], "device_queue_full");

    server.stop().await;
}
