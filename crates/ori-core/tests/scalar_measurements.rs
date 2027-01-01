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
    api.post("sessions", json!({"id":"s","name":"Scalar","streams":[
        {"id":"probe","device":"Probe","role":"sensor","level_unit":"°C","settings":{"adapter":"scalar-sim","period_s":0.02}},
        {"id":"rx","device":"RX","role":"receiver","level_unit":"s_meter_count"}]})).await;
    let listed = api.get("sessions").await;
    let probe = &listed[0]["streams"][0];
    assert_eq!(probe["role"], "simulator");
    assert_eq!(probe["capabilities"], json!(["ori.sensor.v1"]));
    serde_json::from_value::<ori_contracts::Session>(listed[0].clone()).unwrap();
    let root = "sessions/s/streams/probe/scalar-measurements";
    assert_eq!(api.get(root).await, json!({"items":[]}));
    api.post("sessions/s/start", json!({})).await;
    api.post("sessions/s/streams/probe/start", json!({})).await;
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
    api.post("sessions/s/stop", json!({})).await;

    let contract: Value = serde_json::from_str(RUNTIME_OPENAPI_V1_JSON).unwrap();
    let schemas = &contract["components"]["schemas"];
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
        ("sessions/s/streams/none/scalar-measurements".into(), 404),
        ("sessions/s/streams/rx/scalar-measurements".into(), 409),
    ] {
        assert_eq!(api.call(&path, None).await.0, status, "{path}");
    }
    assert!(api.call(root, Some(json!({}))).await.0 >= 400);
    core.request_shutdown();
    tokio::time::timeout(Duration::from_secs(5), serving)
        .await
        .unwrap()
        .unwrap()
        .unwrap();
}
