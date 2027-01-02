//! The driver catalog is served over HTTP behind its capability flag.
use ori_contracts::RUNTIME_OPENAPI_V1_JSON;
use ori_core::{Core, CoreConfig};
use serde_json::Value;
use std::time::Duration;

async fn serve(config: CoreConfig) -> (u16, Value, Value, u16) {
    let core = Core::open(config).await.unwrap();
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let url = format!("http://{}/api/v1", listener.local_addr().unwrap());
    let owned = core.clone();
    let serving = tokio::spawn(async move { owned.serve(listener).await });
    let get = |path: &str| reqwest::get(format!("{url}/{path}"));
    let capabilities: Value = get("capabilities").await.unwrap().json().await.unwrap();
    let response = get("sensor-drivers").await.unwrap();
    let status = response.status().as_u16();
    let catalog: Value = response.json().await.unwrap();
    let invalid = get("sensor-drivers?probe=1")
        .await
        .unwrap()
        .status()
        .as_u16();
    core.request_shutdown();
    tokio::time::timeout(Duration::from_secs(5), serving)
        .await
        .unwrap()
        .unwrap()
        .unwrap();
    (status, capabilities, catalog, invalid)
}

#[tokio::test]
async fn driver_catalog_matches_the_runtime_contract() {
    let directory = tempfile::tempdir().unwrap();
    let (status, capabilities, catalog, invalid) =
        serve(CoreConfig::replay(directory.path())).await;
    assert_eq!(
        capabilities["data"]["features"]["sensor_driver_registry"],
        true
    );
    assert_eq!((status, invalid), (200, 400));
    let contract: Value = serde_json::from_str(RUNTIME_OPENAPI_V1_JSON).unwrap();
    assert!(contract["paths"]["/api/v1/sensor-drivers"]["get"].is_object());
    let schemas = &contract["components"]["schemas"];
    let conforms = |name: &str, value: &Value| {
        let schema = &schemas[name];
        for key in schema["required"].as_array().unwrap() {
            assert!(value.get(key.as_str().unwrap()).is_some(), "{name}.{key}");
        }
        for key in value.as_object().unwrap().keys() {
            assert!(schema["properties"].get(key).is_some(), "{name}.{key}");
        }
    };
    let data = &catalog["data"];
    conforms("SensorDriverCatalog", data);
    let drivers = data["drivers"].as_array().unwrap();
    assert!(drivers.iter().any(|d| d["id"] == "tinysa-sim"));
    for driver in drivers {
        conforms("SensorDriver", driver);
        conforms("SensorDriverConnection", &driver["connection"]);
        for channel in driver["channels"].as_array().unwrap() {
            conforms("SensorDriverChannel", channel);
        }
        for setting in driver["settings"].as_array().unwrap() {
            conforms("SensorDriverSetting", setting);
        }
    }
}

#[tokio::test]
async fn shadow_core_does_not_offer_the_catalog() {
    let directory = tempfile::tempdir().unwrap();
    let (status, capabilities, _, _) = serve(CoreConfig::new(directory.path())).await;
    assert_eq!(
        capabilities["data"]["features"]["sensor_driver_registry"],
        false
    );
    assert_eq!(status, 503);
}
