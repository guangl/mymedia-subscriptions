//! Captured from the legacy service using synthetic subscriptions, sequential
//! UUIDs and a fixed clock. Keep the input bytes separate from its API responses
//! so read-only requests also exercise the original on-disk format.
use serde_json::{Map, Value, json};
use std::{
    collections::BTreeMap,
    fs,
    io::Write,
    path::Path,
    process::{Command, Stdio},
};
use support::Service;
use tempfile::TempDir;

mod support;

const STATE: &[u8] = include_bytes!("fixtures/legacy-state.json");
const CONTRACT: &[u8] = include_bytes!("fixtures/legacy-contract.json");
const EXTENDED: &[u8] = include_bytes!("fixtures/legacy-people-quality.json");
const EXTENDED_CONTRACT: &[u8] = include_bytes!("fixtures/legacy-people-quality-contract.json");

#[test]
fn preview_accepts_legacy_inventory_on_stdin() {
    let dir = TempDir::new().unwrap();
    let mut child = Command::new(env!("CARGO_BIN_EXE_mymedia-subscriptions"))
        .arg("preview")
        .env_clear()
        .current_dir(dir.path())
        .stdin(Stdio::piped())
        .spawn()
        .unwrap();
    let input = json!([[{"title":"Show","season":1,"url":"https://example.org/rss","enable":false}],{"Show/1":["Show S01E02.mkv"]}]);
    child
        .stdin
        .take()
        .unwrap()
        .write_all(input.to_string().as_bytes())
        .unwrap();
    assert!(child.wait().unwrap().success());
    let state: Value =
        serde_json::from_slice(&fs::read(dir.path().join("demo/acceptance.json")).unwrap())
            .unwrap();
    assert_eq!(state["inventory"], input[1]);
    assert_eq!(state["shows"].as_object().unwrap().len(), 1);
    assert_eq!(state["live"], false);
    assert_eq!(state["jobs"], json!({}));
}

fn preview(path: &Path, private: bool) -> Service {
    Service::start(&BTreeMap::from([
        ("STATE".into(), path.to_str().unwrap().into()),
        ("TOKEN".into(), "test-only-compatibility".into()),
        ("PREVIEW".into(), "1".into()),
        ("AV_PREVIEW".into(), if private { "1" } else { "0" }.into()),
    ]))
}

fn compare_views(service: &Service, expected: &Value, path: &Path, original: &[u8]) {
    for (view, body) in [
        ("full", json!({})),
        ("compact", json!({"compact":true})),
        ("readiness", json!({"_readiness":true})),
    ] {
        assert_eq!(service.post("state", body), expected[view], "{view}");
        assert_eq!(fs::read(path).unwrap(), original, "{view} rewrote state");
    }
}

fn by_kind(view: &Value) -> Value {
    let mut result = Map::new();
    for show in view["shows"].as_object().unwrap().values() {
        let mut fields = show.as_object().unwrap().clone();
        fields.remove("updated");
        let kind = show["kind"].as_str().unwrap();
        assert!(
            result
                .insert(kind.to_owned(), Value::Object(fields))
                .is_none()
        );
    }
    Value::Object(result)
}

#[test]
fn reads_legacy_snapshots_and_round_trips_all_four_subscription_kinds() {
    let dir = TempDir::new().unwrap();
    let path = dir.path().join("state.json");
    fs::write(&path, STATE).unwrap();
    let expected: Value = serde_json::from_slice(CONTRACT).unwrap();
    let service = preview(&path, true);
    compare_views(&service, &expected, &path, STATE);
    let keys: Vec<_> = expected["full"]["shows"]
        .as_object()
        .unwrap()
        .keys()
        .collect();
    assert_eq!(
        service.post("toggle", json!({"keys":keys,"enabled":false})),
        expected["toggle"]
    );
    let paused = service.post("state", json!({}));
    for key in &keys {
        assert_eq!(paused["shows"][*key]["enabled"], false);
    }
    assert_eq!(
        service.post("interval", json!({"minutes":6000})),
        expected["interval"]
    );
    for key in keys {
        assert_eq!(
            service.post("delete", json!({"key":key})),
            expected["delete"][key]
        );
    }
    assert_eq!(service.post("state", json!({}))["shows"], json!({}));
    for (index, show) in expected["shows"].as_array().unwrap().iter().enumerate() {
        assert_eq!(
            service.post("save", json!({"show":show})),
            expected["saved"][index]
        );
    }
    let view = service.post("state", json!({}));
    assert_eq!(by_kind(&view), expected["resaved"]);
    assert_eq!(view["interval"], 1440);
    drop(service);
    let restarted = preview(&path, true);
    assert_eq!(restarted.post("state", json!({})), view);
}

#[test]
fn projects_legacy_credits_and_upgrade_queues_without_exposing_internal_records() {
    let dir = TempDir::new().unwrap();
    let path = dir.path().join("state.json");
    fs::write(&path, EXTENDED).unwrap();
    let expected: Value = serde_json::from_slice(EXTENDED_CONTRACT).unwrap();
    let service = preview(&path, true);
    compare_views(&service, &expected, &path, EXTENDED);
    assert_eq!(
        service.expect("quality", json!({"op":"advance"}), 400),
        json!({"detail":"验收副本禁止调度和下载"})
    );
    drop(service);
    let public = preview(&path, false);
    assert_eq!(public.post("state", json!({})), expected["public"]);
    let private_key = &expected["full"]["people"][2]["key"];
    assert_eq!(
        public.expect("people", json!({"op":"unfollow","key":private_key}), 400),
        json!({"detail":"人物订阅不存在"})
    );
    assert_eq!(fs::read(&path).unwrap(), EXTENDED);
}

#[test]
fn editing_an_imported_person_preserves_pinned_aliases_and_upgrade_receipts() {
    let dir = TempDir::new().unwrap();
    let path = dir.path().join("state.json");
    fs::write(&path, EXTENDED).unwrap();
    let mut expected: Value = serde_json::from_slice(EXTENDED).unwrap();
    let service = preview(&path, true);
    let key = expected["people"]
        .as_object()
        .unwrap()
        .iter()
        .find(|(_, rule)| rule["kind"] == "av")
        .unwrap()
        .0
        .clone();
    assert_eq!(
        service.post("people", json!({"op":"toggle","key":key,"enabled":false})),
        json!({"ok":true})
    );
    drop(service);
    expected["people"][&key]["enabled"] = json!(false);
    let saved: Value = serde_json::from_slice(&fs::read(&path).unwrap()).unwrap();
    assert_eq!(saved, expected);
    let restarted = preview(&path, true);
    let current = restarted.post("state", json!({}));
    let person = current["people"]
        .as_array()
        .unwrap()
        .iter()
        .find(|rule| rule["key"] == key)
        .unwrap();
    assert_eq!(person["enabled"], false);
    assert!(person.get("_profile").is_none());
    assert_eq!(
        restarted.post("people", json!({"op":"unfollow","key":key})),
        json!({"ok":true})
    );
    expected["people"]
        .as_object_mut()
        .unwrap()
        .remove(&key)
        .unwrap();
    let saved: Value = serde_json::from_slice(&fs::read(&path).unwrap()).unwrap();
    assert_eq!(saved, expected);
}

#[test]
fn legacy_quality_plan_respects_pause_and_persists_busy_retries_across_restarts() {
    let dir = TempDir::new().unwrap();
    let path = dir.path().join("state.json");
    fs::write(&path, EXTENDED).unwrap();
    let env = BTreeMap::from([
        ("STATE".into(), path.to_str().unwrap().into()),
        ("TOKEN".into(), "test-only-compatibility".into()),
        (
            "LIBRARY".into(),
            dir.path().join("unmounted").to_str().unwrap().into(),
        ),
    ]);
    let plan = json!({"op":"plan","month":"2026-05"});
    let service = Service::start(&env);
    assert_eq!(service.post("quality", plan.clone()), json!({}));
    assert_eq!(
        service.expect("quality", json!({"op":"defer","itemId":"movie-a"}), 400),
        json!({"detail":"调度已暂停"})
    );
    assert_eq!(fs::read(&path).unwrap(), EXTENDED);
    drop(service);

    // Replay the live variant without connecting an actual downloader. The
    // deliberately missing mount prevents the background worker from acting.
    let mut original: Value = serde_json::from_slice(EXTENDED).unwrap();
    original["live"] = json!(true);
    fs::write(&path, serde_json::to_vec(&original).unwrap()).unwrap();
    let service = Service::start(&env);
    assert_eq!(
        service.post("quality", plan.clone()),
        json!({"itemId":"movie-a"})
    );
    service.post(
        "quality",
        json!({"op":"defer","itemId":"movie-a","busy":true}),
    );
    assert_eq!(
        service.post("quality", plan.clone()),
        json!({"itemId":"movie-b"})
    );
    drop(service);
    let resumed = Service::start(&env);
    assert_eq!(resumed.post("quality", plan), json!({"itemId":"movie-b"}));
    let saved: Value = serde_json::from_slice(&fs::read(path).unwrap()).unwrap();
    for field in ["_upgrades", "_revisions", "people"] {
        assert_eq!(saved[field], original[field], "{field}");
    }
    assert_eq!(
        saved["_quality"]["remaining"],
        original["_quality"]["remaining"]
    );
    assert!(saved["_quality"]["retry"]["movie-a"].is_number());
}
