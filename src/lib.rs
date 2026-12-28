//! Read-only discovery. No subscription store, scheduler, downloader or library access.
use serde_json::Value;
#[cfg(not(any(test, feature = "fixtures")))]
use std::env::var as config;
#[cfg(any(test, feature = "fixtures"))]
use support::config;

pub mod anime;
pub mod archive;
pub mod catalog;
pub mod feeds;
pub mod file_names;
pub mod model;
pub mod network;
pub mod people;
pub mod releases;
pub mod season_packs;
#[cfg(any(test, feature = "fixtures"))]
#[path = "../tests/unit/support/tests.rs"]
pub mod support;
#[cfg(any(test, feature = "fixtures"))]
#[path = "../tests/unit/fixtures.rs"]
mod tests;
pub mod torrent;

type Result<T> = std::result::Result<T, &'static str>;

fn var(key: &str) -> String {
    config(key).unwrap_or_default()
}
fn s(v: &Value) -> &str {
    v.as_str().unwrap_or_default()
}
fn num(v: &Value) -> i64 {
    v.as_i64()
        .unwrap_or_else(|| v.as_f64().unwrap_or_default() as i64)
}
fn rows(v: &Value) -> &[Value] {
    v.as_array().map(Vec::as_slice).unwrap_or_default()
}
fn entries(v: &Value) -> impl Iterator<Item = (&String, &Value)> {
    v.as_object().into_iter().flatten()
}
fn remove(v: &mut Value, k: &str) {
    if let Some(map) = v.as_object_mut() {
        map.remove(k);
    }
}
fn project(v: &Value, fields: &[&str]) -> Value {
    Value::Object(
        entries(v)
            .filter(|(k, _)| fields.contains(&k.as_str()))
            .map(|(k, v)| (k.clone(), v.clone()))
            .collect(),
    )
}
fn merge(v: &mut Value, fields: Value) {
    for (k, x) in entries(&fields) {
        v[k] = x.clone();
    }
}
