//! The public receive-session route, committed records, and source-scoped lookup.
use crate::{Core, CoreConfig};
use axum::{
    body::{Body, to_bytes},
    extract::{ConnectInfo, State},
    http::Request,
};
use serde_json::{Value, json};
use std::sync::Arc;

async fn call(core: &Arc<Core>, path: &str, body: Option<Value>) -> (u16, Value) {
    let data = body.as_ref().map(Value::to_string).unwrap_or_default();
    let request = Request::builder()
        .method(if body.is_some() { "POST" } else { "GET" })
        .uri(path)
        .header("Host", "localhost")
        .header("content-type", "application/json")
        .header("content-length", data.len())
        .body(Body::from(data))
        .unwrap();
    let response = crate::http::handle(
        State(core.clone()),
        ConnectInfo("127.0.0.1:12345".parse().unwrap()),
        request,
    )
    .await;
    let status = response.status().as_u16();
    (
        status,
        serde_json::from_slice(&to_bytes(response.into_body(), 1 << 20).await.unwrap()).unwrap(),
    )
}

fn session() -> Value {
    json!({"id":"lab","name":"Synthetic bench", "metadata":{"receive_only":true,"replay":true,"duty_plan":"crosscheck"},
        "streams":[
            {"id":"a","device":"tinySA Ultra","role":"spectrum_analyzer","level_unit":"dBm","settings":{"adapter":"tinysa-serial","start_hz":100000000,"stop_hz":101110000}},
            {"id":"b","device":"RF Explorer 3G Combo","role":"spectrum_analyzer","level_unit":"dBm","settings":{"adapter":"rf-explorer-3g-serial","start_hz":100000000,"stop_hz":101110000}},
            {"id":"r","device":"AR-DV1","role":"receiver","level_unit":"s_meter_count","settings":{"adapter":"ardv1-serial","frequency_hz":100010000}}]})
}

#[tokio::test]
async fn duty_evidence_validates_crosscheck_and_disjoint_plans_at_creation() {
    let dir = tempfile::tempdir().unwrap();
    let core = Core::open(CoreConfig::replay(dir.path())).await.unwrap();
    let mut draft = session();
    draft["metadata"]["duty_plan"] = json!("coverage_split");
    assert_eq!(
        call(&core, "/api/v1/sessions", Some(draft.clone())).await.0,
        400
    );
    draft["streams"][1]["settings"]["start_hz"] = json!(101120000);
    draft["streams"][1]["settings"]["stop_hz"] = json!(102230000);
    assert_eq!(call(&core, "/api/v1/sessions", Some(draft)).await.0, 201);
    core.close().await.unwrap();
}

#[tokio::test]
async fn duty_evidence_only_corroborates_measured_fresh_bins_and_reopens_each_original() {
    let dir = tempfile::tempdir().unwrap();
    let core = Core::open(CoreConfig::replay(dir.path())).await.unwrap();
    assert_eq!(
        call(&core, "/api/v1/sessions", Some(session())).await.0,
        201
    );
    let root = "/api/v1/sessions/lab/duty-evidence";
    let (status, body) = call(&core, root, None).await;
    assert_eq!(status, 200, "{body}");
    assert_eq!(body["data"]["classification"], "insufficient_evidence");
    assert_eq!(body["data"]["sources"].as_array().unwrap().len(), 3);
    for (stream, adapter) in [("a", "tinysa-serial"), ("b", "rf-explorer-3g-serial")] {
        let mut frames = vec![];
        for i in 0..28 {
            let at = format!("2026-01-01T00:{:02}:{:02}Z", i * 4 / 60, i * 4 % 60);
            frames.push(json!({"id":format!("{stream} frame/{i}"),"stream_id":stream,"session_id":"lab",
                "interval":{"started_at":at,"ended_at":at},"frequencies_hz":[100000000,100010000,100020000],"levels":[-80,if i==27 {-40} else {-81},-79],"level_unit":"dBm",
                "settings":{"adapter":adapter,"simulated":true,"settings_source":"synthetic_fixture","detector":"normal","artifact_kind":"raw_spectrum"}}));
        }
        core.archive().unwrap().append_sweeps(frames).await.unwrap();
    }
    let at = "2026-01-01T00:01:48Z";
    let (_, view) = call(&core, &format!("{root}?at={at}"), None).await;
    let data = &view["data"];
    assert_eq!(data["frequency_hz"], 100010000, "{data}");
    assert_eq!(data["classification"], "corroborated_candidate", "{data}");
    assert_eq!(data["alert"], false);
    assert_eq!(data["sources"][2]["coverage"], "missing");
    let row = &data["sources"][0];
    assert_eq!(row["baseline_p95_dbm"], -81.);
    assert_eq!(row["bin_index"], 1);
    let href = row["source_href"].as_str().unwrap();
    assert_eq!(call(&core, href, None).await.1["data"]["id"], "a frame/27");
    assert_eq!(
        call(&core, &href.replace("/streams/a/", "/streams/b/"), None)
            .await
            .0,
        404
    );
    let archive = core.archive().unwrap();
    let mut later = archive.get_sweep("b frame/27").await.unwrap().unwrap();
    later["id"] = json!("later-b");
    later["interval"] =
        json!({"started_at":"2026-01-01T00:01:52Z","ended_at":"2026-01-01T00:01:52Z"});
    archive.append_sweeps(vec![later.clone()]).await.unwrap();
    let obs = json!({"id":"check","stream_id":"r","session_id":"lab","interval":later["interval"],
        "frequency_hz":100010000,"level":121,"level_unit":"s_meter_count","mode":"FM",
        "metadata":{"simulated":true,"observed_frequency_hz":100010000}});
    archive.append_observations(vec![obs]).await.unwrap();
    let (_, late) = call(
        &core,
        &format!("{root}?at=2026-01-01T00:01:52Z&frequency_hz=100010000"),
        None,
    )
    .await;
    assert_eq!(late["data"]["classification"], "candidate", "{late}");
    let rows = &late["data"]["sources"];
    assert_eq!(rows[0]["candidate"], true);
    assert_eq!(rows[1]["candidate"], true);
    assert_eq!(rows[2]["smaller_is_stronger"], true);
    assert_eq!(rows[2]["level"], 121.);
    assert_eq!(rows[2]["candidate"], false);
    assert_eq!(rows[2]["quality"], "measured");
    later["id"] = json!("overloaded-b");
    later["interval"] =
        json!({"started_at":"2026-01-01T00:01:53Z","ended_at":"2026-01-01T00:01:53Z"});
    later["settings"]["overload"] = json!(true);
    archive.append_sweeps(vec![later]).await.unwrap();
    let (_, bad) = call(
        &core,
        &format!("{root}?at=2026-01-01T00:01:53Z&frequency_hz=100010000"),
        None,
    )
    .await;
    assert_eq!(bad["data"]["sources"][1]["quality"], "unqualified", "{bad}");
    assert_eq!(bad["data"]["sources"][1]["candidate"], false);
    let (_, frozen) = call(&core, &format!("{root}?at={at}"), None).await;
    assert_eq!(frozen["data"], *data);
    let (_, between) = call(
        &core,
        &format!("{root}?at={at}&frequency_hz=100005000"),
        None,
    )
    .await;
    assert_eq!(between["data"]["classification"], "insufficient_evidence");
    assert_eq!(between["data"]["sources"][0]["coverage"], "unmeasured");
    let (_, stale) = call(&core, &format!("{root}?at=2026-01-01T00:02:05Z"), None).await;
    assert_eq!(stale["data"]["sources"][0]["quality"], "stale");
    core.close().await.unwrap();
}

#[tokio::test]
async fn duty_evidence_fast_capture_can_build_a_sixty_second_reference() {
    let dir = tempfile::tempdir().unwrap();
    let core = Core::open(CoreConfig::replay(dir.path())).await.unwrap();
    assert_eq!(
        call(&core, "/api/v1/sessions", Some(session())).await.0,
        201
    );
    let start = chrono::DateTime::parse_from_rfc3339("2026-01-01T00:00:00Z").unwrap();
    let mut rows = Vec::new();
    for i in 0..=700 {
        let at = (start + chrono::Duration::milliseconds(i * 100)).to_rfc3339();
        rows.push(json!({"id":format!("fast-{i}"),"session_id":"lab","stream_id":"a",
            "interval":{"started_at":at,"ended_at":at},"frequencies_hz":[100000000,100010000],"level_unit":"dBm",
            "levels":[-90,if i==700{-62}else{-90}],"settings":{"adapter":"tinysa-serial","simulated":true}}));
        if rows.len() == 100 || i == 700 {
            core.archive()
                .unwrap()
                .append_sweeps(std::mem::take(&mut rows))
                .await
                .unwrap();
        }
    }
    let (_, view) = call(
        &core,
        "/api/v1/sessions/lab/duty-evidence?at=2026-01-01T00:01:10Z&frequency_hz=100010000",
        None,
    )
    .await;
    assert_eq!(view["data"]["classification"], "candidate", "{view}");
    assert!(
        view["data"]["sources"][0]["baseline_source_ids"]
            .as_array()
            .unwrap()
            .len()
            <= 65
    );
    core.close().await.unwrap();
}
