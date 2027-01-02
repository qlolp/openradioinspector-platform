//! Sweep comparison and named references answer over HTTP without a Python worker.

#[path = "../../ori-monitoring/tests/analysis_support/compare_close.rs"]
mod close;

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
        include_bytes!("../../../contracts/fixtures/native-analysis/compare.json"),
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

async fn analyze(server: &Server, case: &Value) -> (u16, Value) {
    let payload = &case["payload"];
    if case["method"] != "compare_sweeps" {
        return server.request(&route(case), Some(payload)).await;
    }
    let id = |key: &str| encode_path_segment(payload[key].as_str().unwrap());
    let path = format!(
        "/api/v1/sessions/{}/sweep-comparison?reference_id={}&target_id={}",
        encode_path_segment(case["session_id"].as_str().unwrap()),
        id("reference_id"),
        id("target_id")
    );
    server.request(&path, None).await
}

#[tokio::test]
async fn comparisons_match_the_oracle_through_the_archive() {
    const REPLAYED: [&str; 14] = [
        "pair",
        "self",
        "duplicates-and-metadata",
        "grid",
        "average",
        "sixteen",
        "settings-differ",
        "missing-target",
        "regions",
        "ties",
        "invalid-float-bins",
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
        let (status, reply) = analyze(&server, &case).await;
        let expected = &case["expected"];
        if let Some(error) = expected.get("error") {
            assert_eq!(json!(status), error["status"], "{name}: {reply}");
            assert_eq!(reply["error"]["code"], error["code"], "{name}");
            assert_eq!(reply["error"]["message"], error["message"], "{name}");
        } else {
            assert_eq!(status, 200, "{name}: {reply}");
            close::assert_close(&reply["data"], &expected["result"], name);
        }
        assert_eq!(server.request(history, None).await, before, "{name}");
        server.stop().await;
    }
    assert_eq!(replayed, 20);
}

#[tokio::test]
async fn named_references_are_validated_natively() {
    let cases = cases();
    let case = cases
        .iter()
        .find(|case| case["name"] == "compare_sweeps/no-settings")
        .unwrap();
    let directory = tempfile::tempdir().unwrap();
    seed(directory.path(), case).await;
    let server = Server::start(CoreConfig::replay(directory.path())).await;
    let (_, capabilities) = server.request("/api/v1/capabilities", None).await;
    for feature in [
        "sweep_comparison",
        "averaged_sweep_reference",
        "averaged_sweep_change_detection",
        "named_sweep_references",
    ] {
        assert_eq!(capabilities["data"]["features"][feature], true, "{feature}");
    }
    let path = format!(
        "/api/v1/sessions/{}/sweep-references",
        encode_path_segment(case["session_id"].as_str().unwrap())
    );
    let (status, reply) = server
        .request(&path, Some(&json!({"name": "bad", "sweep_id": "r"})))
        .await;
    assert_eq!(status, 409, "{reply}");
    assert_eq!(reply["error"]["code"], "comparison_incompatible");
    let body = json!({"name": "baseline", "sweep_id": "t"});
    let (status, saved) = server.request(&path, Some(&body)).await;
    assert_eq!(status, 201, "{saved}");
    assert_eq!(saved["data"]["sweep_id"], "t");
    let (status, again) = server.request(&path, Some(&body)).await;
    assert_eq!((status, &again["data"]), (200, &saved["data"]));
    let (_, list) = server
        .request(&format!("{path}?stream_id=spectrum"), None)
        .await;
    assert_eq!(list["data"]["items"], json!([saved["data"]]));
    server.stop().await;
}
