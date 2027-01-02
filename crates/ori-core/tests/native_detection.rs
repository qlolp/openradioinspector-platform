//! Automatic detection creates candidates without a Python worker.

use ori_contracts::{parse_json_value, to_json_vec};
use ori_core::{Core, CoreConfig};
use serde_json::{Value, json};
use std::time::Duration;
use tokio::net::TcpListener;

const BASE: &str = "/api/v1/sessions/automation-http-oracle";

async fn call(url: &str, path: &str, payload: Option<Value>) -> Value {
    let client = reqwest::Client::new();
    let target = format!("{url}{path}");
    let request = match payload {
        Some(payload) => client
            .post(target)
            .header("Content-Type", "application/json")
            .body(to_json_vec(&payload).unwrap()),
        None => client.get(target),
    };
    let response = request.send().await.unwrap();
    let status = response.status();
    let body = parse_json_value(&response.bytes().await.unwrap(), 1_048_576).unwrap();
    assert!(status.is_success(), "{path}: {status} {body}");
    body["data"].clone()
}

async fn detect(config: CoreConfig) {
    let oracle = parse_json_value(
        include_bytes!("fixtures/automation-http-python.json"),
        65_536,
    )
    .unwrap();
    let core = Core::open(config).await.unwrap();
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let url = format!("http://{}", listener.local_addr().unwrap());
    let serving = core.clone();
    let task = tokio::spawn(async move { serving.serve(listener).await });

    let capabilities = call(&url, "/api/v1/capabilities", None).await;
    assert_eq!(
        capabilities["features"]["automatic_candidate_detection"],
        true
    );
    call(
        &url,
        "/api/v1/sessions",
        Some(json!({"id":"automation-http-oracle","name":"Native detection","streams":[
            {"id":"spectrum","device":"Owned synthetic analyzer","role":"spectrum_analyzer","level_unit":"dBm","settings":{"adapter":"tinysa-sim"}},
            {"id":"receiver","device":"Owned synthetic receiver","role":"receiver","level_unit":"s_meter_count","settings":{"adapter":"ardv1-sim"}}
        ]})),
    )
    .await;
    let policy = format!("{BASE}/automatic-detection");
    assert_eq!(call(&url, &policy, None).await["policy"]["enabled"], false);
    call(
        &url,
        &policy,
        Some(json!({"enabled":true,"interval_seconds":0.1,"threshold_dbm":-60.0})),
    )
    .await;
    call(&url, &format!("{BASE}/start"), Some(json!({}))).await;

    let source = oracle["draft_opt_in"]["sweep"].clone();
    let mut repeat = source.clone();
    repeat["id"] = json!("repeat");
    for sweep in [source, repeat] {
        call(&url, &format!("{BASE}/sweeps"), Some(sweep)).await;
    }
    let mut status = Value::Null;
    for _ in 0..500 {
        status = call(&url, &policy, None).await["runtime"].clone();
        if status["sweeps_processed"] == 2 || !status["last_error"].is_null() {
            break;
        }
        tokio::time::sleep(Duration::from_millis(20)).await;
    }
    assert_eq!(status["sweeps_processed"], 2, "{status}");
    assert_eq!(status["candidates_created"], 2, "{status}");
    assert_eq!(status["duplicates_suppressed"], 2, "{status}");

    let expected = &oracle["draft_opt_in"]["candidates"];
    let fields = expected[0].as_object().unwrap();
    let mut candidates: Vec<Value> = call(&url, &format!("{BASE}/candidates"), None)
        .await
        .as_array()
        .unwrap()
        .iter()
        .map(|candidate| {
            Value::Object(
                fields
                    .keys()
                    .map(|key| (key.clone(), candidate[key].clone()))
                    .collect(),
            )
        })
        .collect();
    candidates.sort_by_key(|candidate| candidate["center_frequency_hz"].as_u64().unwrap());
    assert_eq!(&json!(candidates), expected);
    assert_eq!(
        call(&url, &format!("{BASE}/investigations"), None).await,
        json!([])
    );

    core.request_shutdown();
    tokio::time::timeout(Duration::from_secs(5), task)
        .await
        .unwrap()
        .unwrap()
        .unwrap();
}

#[tokio::test]
async fn detection_matches_python_without_a_worker() {
    let directory = tempfile::tempdir().unwrap();
    detect(CoreConfig::replay(directory.path())).await;
}

#[tokio::test]
async fn native_detection_wins_over_a_configured_worker() {
    let directory = tempfile::tempdir().unwrap();
    let mut config = CoreConfig::replay(directory.path());
    // A worker that cannot start proves the native detector answered.
    config.analysis_worker = Some(ori_runtime::worker::WorkerSpec {
        program: directory.path().join("absent-worker"),
        args: Vec::new(),
        environment: Default::default(),
        deadline_ms: 5000,
        require_hard_memory: false,
        linux_cgroup: None,
    });
    detect(config).await;
}
