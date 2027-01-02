//! The analyses behind the WebUI field-strength and RF Explorer panels answer
//! over HTTP without a Python worker, on every platform.

#[path = "../../ori-monitoring/tests/analysis_support/tolerant.rs"]
mod tolerant;

use ori_archive::{Archive, ArchiveConfig};
use ori_contracts::{encode_path_segment, parse_json_value, to_json_vec};
use ori_core::{Core, CoreConfig};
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
        include_bytes!("../../../contracts/fixtures/native-analysis/web-analyses.json"),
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
async fn web_analyses_match_the_oracle_through_the_archive() {
    const REPLAYED: [&str; 16] = [
        "interpolated",
        "unknown-uncertainty",
        "wrong-chain",
        "flat",
        "whole-window",
        "off-grid",
        "gaps",
        "generic",
        "self",
        "tiles",
        "settings-differ",
        "other-stream",
        "readback",
        "missing-session",
        "invalid-before-missing-session",
        "missing-sweep",
    ];
    let mut replayed = 0;
    for case in cases() {
        let name = case["name"].as_str().unwrap();
        if !REPLAYED.contains(&name.rsplit('/').next().unwrap()) {
            continue;
        }
        replayed += 1;
        let directory = tempfile::tempdir().unwrap();
        seed(directory.path(), &case).await;
        let server = Server::start(CoreConfig::replay(directory.path())).await;
        let history = "/api/v1/events/history?after=0&limit=100";
        let before = server.request(history, None).await;
        let (status, reply) = server.request(&route(&case), Some(&case["payload"])).await;
        let expected = &case["expected"];
        if let Some(error) = expected.get("error") {
            assert_eq!(json!(status), error["status"], "{name}: {reply}");
            assert_eq!(reply["error"]["code"], error["code"], "{name}");
            assert_eq!(reply["error"]["message"], error["message"], "{name}");
        } else {
            assert_eq!(status, 200, "{name}: {reply}");
            tolerant::assert_close(&reply["data"], &expected["result"], name);
        }
        assert_eq!(server.request(history, None).await, before, "{name}");
        let (_, capabilities) = server.request("/api/v1/capabilities", None).await;
        let method = case["method"].as_str().unwrap();
        assert_eq!(capabilities["data"]["features"][method], true, "{method}");
        server.stop().await;
    }
    assert_eq!(replayed, 22);
}
