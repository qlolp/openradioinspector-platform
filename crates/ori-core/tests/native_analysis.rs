//! Native analyses answer over HTTP without a Python worker, on every platform.

use ori_archive::{Archive, ArchiveConfig};
use ori_contracts::{encode_path_segment, parse_json_value, to_json_vec};
use ori_core::{Core, CoreConfig};
use ori_monitoring::{analysis, python_canonical_json};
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
        include_bytes!("../../../contracts/fixtures/native-analysis/observation.json"),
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
async fn observation_analyses_match_the_oracle_through_the_archive() {
    const REPLAYED: [&str; 14] = [
        "full",
        "incomplete",
        "single",
        "zero-cycle",
        "tie-order",
        "other-stream",
        "overlap",
        "missing-session",
        "invalid-before-missing-session",
        "missing-sweep",
        "settings-differ",
        "grid-differs",
        "unit",
        "threshold-1",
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
            assert_eq!(
                python_canonical_json(&reply["data"]).unwrap(),
                python_canonical_json(&expected["result"]).unwrap(),
                "{name}"
            );
        }
        assert_eq!(server.request(history, None).await, before, "{name}");
        server.stop().await;
    }
    assert_eq!(replayed, 2 * REPLAYED.len() - 1);
}

#[tokio::test]
async fn capabilities_follow_the_registry_and_native_kernels_win_over_the_worker() {
    let case = cases().remove(0);
    let directory = tempfile::tempdir().unwrap();
    seed(directory.path(), &case).await;

    let server = Server::start(CoreConfig::replay(directory.path())).await;
    let (_, capabilities) = server.request("/api/v1/capabilities", None).await;
    let features = &capabilities["data"]["features"];
    assert_eq!(features["sweep_intercept"], true);
    assert_eq!(features["observation_conclusion"], true);
    assert_eq!(
        features["sweep_comparison"],
        analysis::lookup("compare_sweeps").is_some()
    );
    assert_eq!(
        features["named_sweep_references"],
        analysis::lookup("compare_sweeps").is_some()
    );
    server.stop().await;

    // A worker that cannot start proves the native kernel answered.
    let mut config = CoreConfig::replay(directory.path());
    config.analysis_worker = Some(ori_runtime::worker::WorkerSpec {
        program: directory.path().join("absent-worker"),
        args: Vec::new(),
        environment: Default::default(),
        deadline_ms: 5000,
        require_hard_memory: false,
        linux_cgroup: None,
    });
    let server = Server::start(config).await;
    let (status, reply) = server.request(&route(&case), Some(&case["payload"])).await;
    assert_eq!(status, 200, "{reply}");
    server.stop().await;
}
