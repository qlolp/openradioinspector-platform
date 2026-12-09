//! The public receive-session route, committed records, and source-scoped lookup.
use crate::{Core, CoreConfig};
use axum::{
    body::{Body, to_bytes},
    extract::{ConnectInfo, State},
    http::Request,
};
use serde_json::{Value, json};
use std::sync::Arc;

pub(crate) async fn call(core: &Arc<Core>, path: &str, body: Option<Value>) -> (u16, Value) {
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

#[tokio::test]
async fn duty_evidence_requires_identified_receive_provenance_for_physical_originals() {
    let dir = tempfile::tempdir().unwrap();
    let core = Core::open(CoreConfig::replay(dir.path())).await.unwrap();
    assert_eq!(
        call(&core, "/api/v1/sessions", Some(session())).await.0,
        201
    );
    let archive = core.archive().unwrap();
    let settings = json!({"adapter":"tinysa-serial","simulated":false,
        "receive_profile":ori_instruments::RECEIVE_PROFILE,
        "device_identity":{"info":"tinySA Ultra ZS405","firmware":ori_instruments::FIRMWARE},
        "settings_source":"command_acknowledged","settings_readback":false,
        "generator_output":"off","generator_output_source":"command_acknowledged","generator_output_readback":false,
        "rbw_hz":10_000,"rbw_requested_hz":10_000,"rbw_applied_state":"unknown","measurement_qualification":{"status":"supported","verified_through_hz":800000000,"reason":null}});
    let bad = [
        json!({"device_mode":"output","generator_output":"on","device_identity":{}}),
        json!({"device_mode":"output"}),
        json!({"generator_output":"unknown"}),
        json!({"generator_output":"on"}),
        json!({"generator_output_source":"unknown"}),
        json!({"generator_output_readback":true}),
        json!({"settings_readback":true}),
        json!({"device_mode_readback":true}),
        json!({"rbw_applied_state":"verified"}),
        json!({"rbw_requested_hz":30000}),
        json!({"rbw_hz":1000,"rbw_requested_hz":1000}),
        json!({"device_identity":{}}),
        json!({"device_identity":{"info":"tinySA Ultra ZS405","firmware":"other"}}),
        json!({"device_identity":{"info":"unrelated","firmware":ori_instruments::FIRMWARE}}),
        json!({"receive_profile":ori_instruments::CONTROL_PROFILE}),
        json!({"measurement_qualification":null}),
        json!({"measurement_qualification":{"status":"partial"}}),
        json!({"measurement_qualification":{"status":"supported","reason":"unverified"}}),
        json!({"measurement_qualification":{"status":"supported","verified_through_hz":1}}),
        json!({"scan_rx_evidence":{"device_mode":"output"}}),
        json!({"instrument":{"device_mode":"output"}}),
    ];
    let start = chrono::DateTime::parse_from_rfc3339("2026-01-01T00:00:00Z").unwrap();
    let timestamp = |i| {
        (start + chrono::Duration::seconds(i * 4))
            .to_rfc3339_opts(chrono::SecondsFormat::Secs, true)
    };
    let path = |i| {
        format!(
            "/api/v1/sessions/lab/duty-evidence?at={}&frequency_hz=100010000",
            timestamp(i)
        )
    };
    let mut sweeps = Vec::new();
    let invalid_baseline = 28 + bad.len();
    for i in 0..invalid_baseline + 28 {
        let mut current = settings.clone();
        if let Some(change) = i.checked_sub(28).and_then(|n| bad.get(n)) {
            current
                .as_object_mut()
                .unwrap()
                .extend(change.as_object().unwrap().clone());
        }
        if i >= invalid_baseline {
            current
                .as_object_mut()
                .unwrap()
                .extend(bad[0].as_object().unwrap().clone());
        }
        let elevated = (27..invalid_baseline).contains(&i) || i == invalid_baseline + 27;
        let at = timestamp(i as i64);
        sweeps.push(json!({"id":format!("physical-{i}"),"stream_id":"a","session_id":"lab",
            "interval":{"started_at":at,"ended_at":at},"frequencies_hz":[100000000,100010000,100020000],
            "levels":[-80,if elevated {-40} else {-81},-79],"level_unit":"dBm","settings":current}));
    }
    archive.append_sweeps(sweeps).await.unwrap();
    let invalid = call(&core, &path((invalid_baseline + 27) as i64), None)
        .await
        .1;
    assert_eq!(
        invalid["data"]["sources"][0]["candidate"], false,
        "{invalid}"
    );
    let view = call(&core, &path(27), None).await.1;
    assert_eq!(view["data"]["sources"][0]["candidate"], true, "{view}");
    for (n, change) in bad.iter().enumerate() {
        let view = call(&core, &path(28 + n as i64), None).await.1;
        let row = &view["data"]["sources"][0];
        assert_eq!(row["quality"], "unqualified", "{change}: {row}");
        assert_eq!(row["candidate"], false);
        assert_eq!(row["baseline_source_ids"], json!([]));
        assert_eq!(row["source_id"], format!("physical-{}", 28 + n));
    }
    core.close().await.unwrap();
}

#[test]
fn duty_verified_receiver_checks_identity_and_mode_against_rx_frame() {
    let raw = json!({"level_unit":"s_meter_count","mode":"FM","frequency_hz":100010000,"level":123,
        "squelch_open":true,"metadata":{"adapter":"ardv1-serial","simulated":false,"frequency_readback":true,
        "frequency_source":"receiver_RX","observed_frequency_hz":100010000,"mode_source":"receiver_RX","observed_mode":"FM",
        "receiver_profile":"ardv1-monitor-v1","receiver_firmware":"2504A","raw_receiver_status":"RX VFA RF0100.01000 ST010.00 MD0F0 LM1231"}});
    assert!(ori_archive::verified_receiver_readback(&raw));
    for (key, value) in [
        ("mode_source", "command_acknowledged"),
        ("observed_mode", "AM"),
        ("receiver_firmware", "unsupported"),
        ("receiver_profile", "legacy-fm-am"),
    ] {
        let mut wrong = raw.clone();
        wrong["metadata"][key] = json!(value);
        assert!(!ori_archive::verified_receiver_readback(&wrong), "{key}");
    }
    let mut wrong = raw;
    wrong["mode"] = json!("AM");
    assert!(!ori_archive::verified_receiver_readback(&wrong));
}

#[tokio::test]
async fn room_visits_compare_real_routes_and_keep_originals() {
    let dir = tempfile::tempdir().unwrap();
    let core = Core::open(CoreConfig::replay(dir.path())).await.unwrap();
    let at = |n: usize| format!("2026-01-01T00:{:02}:{:02}Z", n / 60, n % 60);
    for (id, offset, path) in [("ref", 0, "A"), ("now", 100, "A"), ("changed", 200, "B")] {
        let mut visit = session();
        visit["id"] = json!(id);
        visit["metadata"]["room_visit"] = json!({"site":"Lab","room":"Room 1","receive_path":path});
        for stream in visit["streams"].as_array_mut().unwrap() {
            stream["id"] = json!(format!("{id}-{}", stream["id"].as_str().unwrap()));
        }
        let (status, data) = call(&core, "/api/v1/sessions", Some(visit)).await;
        assert_eq!(status, 201, "{data}");
        let mut frames = vec![];
        for n in 0..24 {
            let weak = if id == "now" && (3..7).contains(&n) {
                4
            } else {
                0
            };
            let recurring = if id == "now" && (n == 9 || n == 13) {
                5
            } else {
                0
            };
            frames.push(json!({"id":format!("{id}-{n}"),"session_id":id,"stream_id":format!("{id}-a"),
                "interval":{"started_at":at(offset+n*3),"ended_at":at(offset+n*3+1)},
                "frequencies_hz":[100000000,100010000,100020000],"levels":[-80+recurring,-80+weak,-80],"level_unit":"dBm",
                "settings":{"adapter":"tinysa-serial","simulated":true,"settings_source":"synthetic_fixture","detector":"normal","artifact_kind":"raw_spectrum"}}));
        }
        let mut second = frames.clone();
        for raw in &mut second {
            raw["id"] = json!(format!("second-{}", raw["id"].as_str().unwrap()));
            raw["stream_id"] = json!(format!("{id}-b"));
            raw["settings"]["adapter"] = json!("rf-explorer-3g-serial");
        }
        frames.extend(second);
        core.archive().unwrap().append_sweeps(frames).await.unwrap();
    }
    let path = "/api/v1/sessions/now/room-comparison?reference=ref";
    let (status, response) = call(&core, path, None).await;
    assert_eq!(status, 200, "{response}");
    let report = &response["data"];
    assert_eq!(
        report["reference"]["originals"][0]
            .as_array()
            .unwrap()
            .len(),
        24
    );
    let episodes = report["streams"][0]["grids"][0]["episodes"]
        .as_array()
        .unwrap();
    assert!(episodes.iter().any(|e| {
        e["frequency_hz"] == 100010000
            && e["methods"]
                .as_array()
                .unwrap()
                .contains(&json!("persistent-shadow"))
    }));
    assert!(episodes.iter().any(|e| {
        e["frequency_hz"] == 100000000
            && e["methods"]
                .as_array()
                .unwrap()
                .contains(&json!("repeated-shadow"))
    }));
    assert_eq!(report["streams"][2]["quality"], "missing_observations");
    let matched = &episodes[0]["second_analyzer"];
    assert_eq!(matched["stream_id"], "now-b");
    assert_eq!(matched["offset_us"], 0);
    assert!(
        report["current"]["originals"][1]
            .as_array()
            .unwrap()
            .iter()
            .any(|r| r["id"] == matched["id"])
    );
    assert_eq!(
        report["streams"][0]["grids"][0]["reference_source_ids"]
            .as_array()
            .unwrap()
            .len(),
        24
    );
    assert_eq!(call(&core, path, None).await.1, response);
    assert_eq!(
        call(
            &core,
            "/api/v1/sessions/changed/room-comparison?reference=ref",
            None
        )
        .await
        .1["data"]["streams"][0]["quality"],
        "receive_path_changed"
    );
    assert_eq!(
        call(
            &core,
            "/api/v1/sessions/ref/room-comparison?reference=now",
            None
        )
        .await
        .1["data"]["streams"][0]["grids"][0]["quality"],
        "reference_not_earlier"
    );
    assert_eq!(
        call(
            &core,
            "/api/v1/sessions/ref/room-comparison?reference=ref",
            None
        )
        .await
        .0,
        400
    );
    core.close().await.unwrap();
}

#[test]
fn host_interval_comparison_keeps_disjoint_measurements_and_missing_sources_distinct() {
    let measured = |start: &str, end: &str| json!({"coverage":"measured","interval":{"started_at":start, "ended_at":end}});
    let a = measured("2026-01-01T00:00:00Z", "2026-01-01T00:00:01Z");
    let b = measured("2026-01-01T00:00:01Z", "2026-01-01T00:00:02Z");
    let c = measured("2026-01-01T00:00:01.000005Z", "2026-01-01T00:00:01.000007Z");
    assert_eq!(
        super::duty_evidence::acquisition_timing(&[a.clone(), b.clone(), c]),
        json!({"gap_us":5,"midpoint_spread_us":1_000_000})
    );
    assert_eq!(
        super::duty_evidence::acquisition_timing(&[a.clone(), b.clone(), b.clone()])["gap_us"],
        0
    );
    assert!(
        super::duty_evidence::acquisition_timing(&[a, b, json!({"coverage":"unmeasured"})])
            .is_null()
    );
}
