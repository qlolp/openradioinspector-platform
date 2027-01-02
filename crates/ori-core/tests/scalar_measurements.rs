//! A simulated scalar sensor runs through the public HTTP API.
use ori_contracts::RUNTIME_OPENAPI_V1_JSON;
use ori_core::{Core, CoreConfig};
use serde_json::{Value, json};
use std::time::Duration;

struct Api(String);
impl Api {
    async fn call(&self, path: &str, body: Option<Value>) -> (u16, Value) {
        let url = format!("{}/{path}", self.0);
        let client = reqwest::Client::new();
        let request = match body {
            Some(body) => client.post(url).json(&body),
            None => client.get(url),
        };
        let response = request.send().await.unwrap();
        let status = response.status().as_u16();
        (status, response.json().await.unwrap_or(Value::Null))
    }
    async fn get(&self, path: &str) -> Value {
        let (status, body) = self.call(path, None).await;
        assert_eq!(status, 200, "{path}: {body}");
        body["data"].clone()
    }
    async fn post(&self, path: &str, body: Value) -> Value {
        let (status, reply) = self.call(path, Some(body)).await;
        assert!(status < 300, "{path}: {status} {reply}");
        reply["data"].clone()
    }
}

fn conforms(schemas: &Value, name: &str, value: &Value) {
    let schema = &schemas[name];
    for key in schema["required"].as_array().unwrap() {
        assert!(value.get(key.as_str().unwrap()).is_some(), "{name}.{key}");
    }
    for key in value.as_object().unwrap().keys() {
        assert!(schema["properties"].get(key).is_some(), "{name}.{key}");
    }
}

#[tokio::test]
async fn simulated_sensor_is_archived_and_readable() {
    let directory = tempfile::tempdir().unwrap();
    let core = Core::open(CoreConfig::replay(directory.path()))
        .await
        .unwrap();
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let api = Api(format!("http://{}/api/v1", listener.local_addr().unwrap()));
    let owned = core.clone();
    let serving = tokio::spawn(async move { owned.serve(listener).await });

    let capabilities = api.get("capabilities").await;
    assert_eq!(capabilities["features"]["scalar_measurements"], true);
    let contract: Value = serde_json::from_str(RUNTIME_OPENAPI_V1_JSON).unwrap();
    let schemas = &contract["components"]["schemas"];
    assert_eq!(
        api.get("sensor-streams").await,
        json!({"schema_version":1,"items":[]})
    );
    let legacy =
        json!({"name":"Old","streams":[{"device":"Probe","role":"sensor","level_unit":"°C"}]});
    assert_eq!(api.call("sessions", Some(legacy)).await.0, 400);
    api.post(
        "sessions",
        json!({"id":"s","name":"Scalar","streams":[
        {"id":"rx","device":"RX","role":"receiver","level_unit":"s_meter_count"}]}),
    )
    .await;
    let draft = json!({"session_id":"s","adapter":"scalar-sim","settings":{"period_s":0.02}});
    let created = api.post("sensor-streams", draft.clone()).await;
    conforms(schemas, "SensorStream", &created);
    conforms(schemas, "SensorStreamWorker", &created["worker"]);
    assert_eq!(created["role"], "sensor");
    assert_eq!(created["simulated"], true);
    let sensor = format!("sensor-streams/{}", created["id"].as_str().unwrap());
    let root = format!("{sensor}/measurements");
    assert_eq!(api.get(&root).await, json!({"items":[]}));
    assert_eq!(
        api.call(&format!("{sensor}/start"), Some(json!({})))
            .await
            .0,
        400
    );
    api.post("sessions/s/start", json!({})).await;
    api.post(&format!("{sensor}/start"), json!({})).await;
    let page = tokio::time::timeout(Duration::from_secs(10), async {
        loop {
            let page = api.get(&format!("{root}?limit=4")).await;
            if page.get("next_before").is_some() {
                return page;
            }
            tokio::time::sleep(Duration::from_millis(20)).await;
        }
    })
    .await
    .unwrap();
    let listed = api.get("sensor-streams?session_id=s").await;
    conforms(schemas, "SensorStreamList", &listed);
    assert_eq!(listed["items"][0]["worker"]["alive"], true);
    assert_eq!(
        api.get("sessions").await[0]["streams"]
            .as_array()
            .unwrap()
            .len(),
        1
    );
    for path in ["workers", "sessions/s/workers"] {
        assert_eq!(api.get(path).await.as_array().unwrap().len(), 1);
    }
    let stopped = api.post(&format!("{sensor}/stop"), json!({})).await;
    assert_eq!(stopped["worker"]["alive"], false);
    api.post(&format!("{sensor}/start"), json!({})).await;
    api.post("sessions/s/stop", json!({})).await;
    assert_eq!(api.get(&sensor).await["worker"]["alive"], false);
    assert_eq!(api.call("sensor-streams", Some(draft)).await.0, 409);
    for bad in [
        (json!({"session_id":"none","adapter":"scalar-sim"}), 404),
        (json!({"session_id":"s","adapter":"tinysa-sim"}), 400),
        (json!({"session_id":"s"}), 400),
    ] {
        assert_eq!(api.call("sensor-streams", Some(bad.0)).await.0, bad.1);
    }
    conforms(schemas, "ScalarMeasurementPage", &page);
    conforms(schemas, "ScalarMeasurement", &page["items"][0]);
    let before = page["next_before"].as_i64().unwrap();
    let older = api.get(&format!("{root}?before={before}")).await;
    assert!(older["items"][0]["sequence"].as_i64().unwrap() < before);
    let one = api.get(&format!("{root}?channel=voltage&limit=2")).await;
    assert!(
        one["items"]
            .as_array()
            .unwrap()
            .iter()
            .all(|i| i["unit"] == "V")
    );
    let latest = api.get(&format!("{root}/latest")).await;
    conforms(schemas, "ScalarLatest", &latest);
    assert_eq!(latest["items"].as_array().unwrap().len(), 3);

    for (path, status) in [
        (format!("{root}?limit=0"), 400),
        (format!("{root}?limit=1001"), 400),
        (format!("{root}?before=%2B1"), 400),
        (format!("{root}?channel=X"), 400),
        (format!("{root}?other=1"), 400),
        (format!("{root}/latest?limit=1"), 400),
        ("sensor-streams?other=1".into(), 400),
        ("sensor-streams?session_id=none".into(), 404),
        ("sensor-streams/none".into(), 404),
        ("sensor-streams/rx/measurements".into(), 404),
    ] {
        assert_eq!(api.call(&path, None).await.0, status, "{path}");
    }
    assert!(api.call(&root, Some(json!({}))).await.0 >= 400);
    core.request_shutdown();
    tokio::time::timeout(Duration::from_secs(5), serving)
        .await
        .unwrap()
        .unwrap()
        .unwrap();
}
