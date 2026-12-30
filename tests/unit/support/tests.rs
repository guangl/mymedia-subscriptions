//! Per-test provider replies and configuration. Nested scopes restore their
//! predecessor even on panic, without mutating process-wide environment variables.
use crate::Result;
use reqwest::blocking::{Request, RequestBuilder, Response};
use serde_json::Value;
use std::{
    cell::RefCell,
    collections::HashMap,
    env::{self, VarError},
    thread::LocalKey,
};
type Route = Box<dyn FnMut(&Request) -> Result<Response>>;
thread_local! {
    static HTTP:RefCell<Option<Route>>=const{RefCell::new(None)};
    static VARS:RefCell<HashMap<String,String>>=RefCell::new(HashMap::new());
}
struct Restore<T: 'static>(&'static LocalKey<RefCell<T>>, Option<T>);
impl<T> Drop for Restore<T> {
    fn drop(&mut self) {
        self.0.set(self.1.take().unwrap())
    }
}
pub fn with_env<T>(vars: &[(&str, &str)], body: impl FnOnce() -> T) -> T {
    let mut scope = VARS.with_borrow(Clone::clone);
    scope.extend(vars.iter().map(|&(k, v)| (k.to_owned(), v.to_owned())));
    let _reset = Restore(&VARS, Some(VARS.replace(scope)));
    body()
}
pub fn index_url(default: &str) -> String {
    if runtime() {
        let port: u16 = env::var("MYMEDIA_TEST_INDEX_PORT")
            .unwrap()
            .parse()
            .unwrap();
        return format!("http://127.0.0.1:{port}/service/search");
    }
    default.into()
}
pub fn runtime() -> bool {
    env::var_os("MYMEDIA_TEST_RUNTIME").is_some()
}
pub fn config(key: &str) -> std::result::Result<String, VarError> {
    if runtime() || env::var_os("MYMEDIA_TEST_GATEWAY").is_some() {
        return env::var(key);
    }
    VARS.with_borrow(|v| v.get(key).cloned().ok_or(VarError::NotPresent))
}
pub fn with_http<T>(
    handler: impl FnMut(&Request) -> Result<Response> + 'static,
    body: impl FnOnce() -> T,
) -> T {
    let _reset = Restore(&HTTP, Some(HTTP.replace(Some(Box::new(handler)))));
    body()
}
pub fn mocking() -> bool {
    HTTP.with_borrow(Option::is_some)
}
pub fn reply(value: Value) -> Result<Response> {
    Ok(axum::http::Response::new(value.to_string()).into())
}
pub fn send(req: RequestBuilder) -> Result<Response> {
    let req = req.build().map_err(|_| "无效请求")?;
    HTTP.with_borrow_mut(|slot| {
        let handler = slot.as_mut().ok_or("测试禁止外部网络请求")?;
        handler(&req)
    })
}
#[cfg_attr(test, test)]
pub fn isolates_nested_configuration_and_replies() {
    with_env(&[("KEY", "one")], || {
        with_env(&[("KEY", "two")], || assert_eq!(crate::var("KEY"), "two"));
        assert_eq!(crate::var("KEY"), "one");
    });
    with_http(
        |r| reply(Value::String(r.url().path().to_owned())),
        || {
            let body = crate::network::fetch("https://public.invalid/test").unwrap();
            assert_eq!(body, br#""/test""#);
        },
    );
    assert!(!mocking());
    let mut absent = Value::Null;
    crate::remove(&mut absent, "missing");
    assert_eq!(absent, Value::Null);
}
