//! Threshold and mask analyses answer over HTTP without a Python worker.

use ori_archive::{Archive, ArchiveConfig};
use ori_contracts::{encode_path_segment, parse_json_value, to_json_vec};
use ori_core::{Core, CoreConfig};
use ori_monitoring::python_canonical_json;
use serde_json::{Value, json};
use std::{sync::Arc, time::Duration};
use tokio::{net::TcpListener, task::JoinHandle};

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
        let serving = core.clone();
        let task = tokio::spawn(async move { serving.serve(listener).await });
        Self { core, url, task }
    }

    async fn request(&self, path: &str, payload: Option<&Value>) -> (u16, Value) {
        let client = reqwest::Client::new();
        let url = format!("{}{path}", self.url);
        let request = match payload {
            Some(payload) => client.post(url).body(to_json_vec(payload).unwrap()),
            None => client.get(url),
        };
        let response = request.send().await.unwrap();
        let status = response.status().as_u16();
        let bytes = response.bytes().await.unwrap();
        (status, parse_json_value(&bytes, 16 * 1024 * 1024).unwrap())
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

fn cases() -> Vec<Value> {
    let fixture = parse_json_value(
        include_bytes!("../../../contracts/fixtures/native-analysis/thresholds.json"),
        16 * 1024 * 1024,
    )
    .unwrap();
    fixture["cases"].as_array().unwrap().clone()
}

fn route(case: &Value) -> String {
    format!(
        "/api/v1/sessions/{}/{}",
        encode_path_segment(case["session_id"].as_str().unwrap()),
        case["method"].as_str().unwrap().replace('_', "-")
    )
}

async fn seed(directory: &std::path::Path, case: &Value) {
    let archive = Archive::open(ArchiveConfig::new(directory.join("sessions.sqlite3"))).unwrap();
    if !case["session"].is_null() {
        archive
            .create_session(case["session"].clone())
            .await
            .unwrap();
        let sweeps = case["sweeps"].as_array().unwrap();
        if !sweeps.is_empty() {
            archive.append_sweeps(sweeps.clone()).await.unwrap();
        }
    }
    archive.close().await.unwrap();
}

#[tokio::test]
async fn threshold_analyses_match_the_oracle_through_the_archive() {
    const REPLAYED: [&str; 12] = [
        "basic",
        "spectrum",
        "flat",
        "two-points",
        "equal-is-not-above",
        "uncovered-low",
        "document-7",
        "bad-window-1",
        "unit",
        "missing-session",
        "invalid-before-missing-session",
        "missing-sweep",
    ];
    let mut replayed = 0;
    for case in cases() {
        let name = case["name"].as_str().unwrap();
        let method = case["method"].as_str().unwrap();
        let short = name.rsplit('/').next().unwrap();
        // The GET route refuses a blank ID itself, before any kernel runs.
        if !REPLAYED.contains(&short)
            || (method == "sweep_threshold" && short == "invalid-before-missing-session")
        {
            continue;
        }
        replayed += 1;
        let directory = tempfile::tempdir().unwrap();
        seed(directory.path(), &case).await;
        let server = Server::start(CoreConfig::replay(directory.path())).await;
        let history = "/api/v1/events/history?after=0&limit=100";
        let before = server.request(history, None).await;
        let payload = &case["payload"];
        let (status, reply) = if method == "sweep_threshold" {
            let path = format!(
                "{}?sweep_id={}&window_points={}&margin_db={}",
                route(&case),
                encode_path_segment(payload["sweep_id"].as_str().unwrap()),
                payload["window_points"],
                payload["margin_db"]
            );
            server.request(&path, None).await
        } else {
            server.request(&route(&case), Some(payload)).await
        };
        let expected = &case["expected"];
        if let Some(error) = expected.get("error") {
            assert_eq!(json!(status), error["status"], "{name}: {reply}");
            assert_eq!(reply["error"]["code"], error["code"], "{name}");
            assert_eq!(reply["error"]["message"], error["message"], "{name}");
        } else {
            assert_eq!(status, 200, "{name}: {reply}");
            assert_eq!(
                python_canonical_json(&reply["data"]).unwrap(),
                python_canonical_json(&expected["result"]).unwrap(),
                "{name}"
            );
        }
        assert_eq!(server.request(history, None).await, before, "{name}");
        let (_, capabilities) = server.request("/api/v1/capabilities", None).await;
        for feature in [
            "adaptive_sweep_threshold",
            "three_sweep_thresholds",
            "spectral_mask_analysis",
        ] {
            assert_eq!(capabilities["data"]["features"][feature], true, "{feature}");
        }
        server.stop().await;
    }
    assert_eq!(replayed, 23);
}
