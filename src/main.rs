//! Independent subscription service. Keep state readers off the writer queue.
use axum::{
    Json, Router,
    extract::{DefaultBodyLimit, Path, State},
    http::{HeaderMap, StatusCode},
    response::{IntoResponse, Response},
    routing::post,
};
use serde_json::{Value, json};
use std::{
    env,
    ffi::OsString,
    fs::{self, File},
    io::Write,
    path::{Path as FilePath, PathBuf},
    sync::{
        Arc, Mutex, RwLock,
        atomic::{AtomicBool, Ordering},
        mpsc,
    },
    thread,
    time::Duration,
};
use subtle::ConstantTimeEq;
use tempfile::NamedTempFile;
use tokio::{net::TcpListener, signal, task::spawn_blocking};
use uuid::Uuid;

#[cfg(not(test))]
use std::env::var as config;
#[cfg(test)]
use support::config;

mod anime;
mod archive;
mod catalog;
mod commands;
mod delivery;
mod downloads;
mod feeds;
mod model;
mod network;
mod people;
mod playback;
mod preview;
mod quality;
mod recovery;
mod releases;
mod scheduler;
mod season_packs;
mod snapshot;
#[cfg(test)]
#[path = "support/tests.rs"]
mod support;
#[cfg(test)]
mod tests;
mod xunlei;

type Result<T> = std::result::Result<T, &'static str>;

fn var(key: &str) -> String {
    config(key).unwrap_or_default()
}
fn id() -> String {
    Uuid::new_v4().simple().to_string()
}
fn now() -> i64 {
    chrono::Utc::now().timestamp()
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
fn write_json(path: &FilePath, v: &Value) -> Result<()> {
    let write = || -> std::io::Result<()> {
        let mut tmp = NamedTempFile::new_in(path.parent().unwrap())?;
        serde_json::to_writer(&mut tmp, v)?;
        tmp.flush()?;
        tmp.as_file().sync_all()?;
        tmp.persist(path)?;
        Ok(())
    };
    write().map_err(|_| "无法保存订阅状态")
}

// Explicit unlock also releases a descriptor briefly inherited by a child
// process between fork and exec, including on a failed state load.
struct StateLock(File);
impl Drop for StateLock {
    fn drop(&mut self) {
        let _ = self.0.unlock();
    }
}

struct Service {
    path: PathBuf,
    _lock: StateLock,
    token: String,
    preview: bool,
    private: bool,
    state: RwLock<Value>,
    writer: Mutex<()>,
    wake: mpsc::SyncSender<()>,
    stopping: AtomicBool,
    archive: Mutex<Option<delivery::Work>>,
    personal: Mutex<Value>,
    choices: Mutex<Value>,
    downloader: Mutex<(i64, Value)>,
}

impl Service {
    fn open(
        path: PathBuf,
        token: String,
        preview: bool,
        private: bool,
    ) -> Result<(Arc<Self>, mpsc::Receiver<()>)> {
        fs::create_dir_all(path.parent().ok_or("状态文件路径无效")?)
            .map_err(|_| "状态目录不可用")?;
        let lock = File::options()
            .create(true)
            .truncate(false)
            .write(true)
            .open(path.with_extension("lock"))
            .map_err(|_| "状态锁不可用")?;
        lock.try_lock().map_err(|_| "订阅服务正在运行")?;
        let lock = StateLock(lock);
        let mut state = json!({"live":false,"interval":15,"shows":{},"status":{},"jobs":{},"history":{},"events":[],"seen":{},"outbox":[],"notes":{},"templates":{},"people":{}});
        match fs::read(&path) {
            Ok(data) => {
                let saved: Value = serde_json::from_slice(&data).map_err(|_| "订阅状态损坏")?;
                if !saved["shows"].is_object() || !saved["live"].is_boolean() {
                    return Err("订阅状态无效");
                }
                merge(&mut state, saved);
                for k in [
                    "shows",
                    "status",
                    "jobs",
                    "history",
                    "people",
                    "templates",
                    "seen",
                    "notes",
                ] {
                    if !state[k].is_object() {
                        return Err("订阅状态无效");
                    }
                }
                if !state["events"].is_array() || !state["outbox"].is_array() {
                    return Err("订阅记录无效");
                }
                for show in state["shows"].as_object_mut().unwrap().values_mut() {
                    if show["kind"] == "anime" {
                        model::normalize_feeds(show)?;
                    }
                    model::validate(show)?;
                }
            }
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => {}
            _ => return Err("无法读取订阅状态"),
        }
        if preview && state["live"] == true {
            return Err("不可使用生产状态作为验收副本");
        }
        let (wake, rx) = mpsc::sync_channel(1);
        let connected = path.with_extension("anibt").is_file();
        Ok((
            Arc::new(Self {
                path,
                _lock: lock,
                token,
                preview,
                private,
                state: RwLock::new(state),
                writer: Mutex::new(()),
                wake,
                stopping: AtomicBool::new(false),
                archive: Mutex::new(None),
                personal: Mutex::new(json!({"connected":connected})),
                choices: Mutex::new(json!({})),
                downloader: Mutex::new((0, Value::Null)),
            }),
            rx,
        ))
    }
    fn stopping(&self) -> bool {
        self.stopping.load(Ordering::Relaxed)
    }
    fn read(&self) -> Value {
        self.state.read().unwrap().clone()
    }
    // Called only by a serialized writer. Publish after durable replacement.
    fn commit(&self, st: &Value) -> Result<()> {
        write_json(&self.path, st)?;
        *self.state.write().unwrap() = st.clone();
        Ok(())
    }
}

async fn api(
    State(service): State<Arc<Service>>,
    Path(action): Path<String>,
    headers: HeaderMap,
    body: axum::body::Bytes,
) -> Response {
    let auth = headers
        .get("authorization")
        .map(|x| x.as_bytes())
        .unwrap_or_default();
    let (status, result) = if service.token.chars().count() < 16
        || !bool::from(auth.ct_eq(format!("Bearer {}", service.token).as_bytes()))
    {
        (
            StatusCode::UNAUTHORIZED,
            json!({"detail":"请输入至少 16 位的服务令牌"}),
        )
    } else if let Ok(b @ Value::Object(_)) = serde_json::from_slice(&body) {
        match spawn_blocking(move || service.command(&action, &b)).await {
            Ok(Ok(v)) => (StatusCode::OK, v),
            Ok(Err(e)) => (StatusCode::BAD_REQUEST, json!({"detail":e})),
            Err(_) => (
                StatusCode::INTERNAL_SERVER_ERROR,
                json!({"detail":"订阅操作失败"}),
            ),
        }
    } else {
        (
            StatusCode::UNPROCESSABLE_ENTITY,
            json!({"detail":[{"type":"dict_type","loc":["body"],"msg":"Input should be a valid dictionary"}]}),
        )
    };
    (status,[("cache-control","no-store"),("content-security-policy","default-src 'self'; img-src 'self' https:; style-src 'self' 'unsafe-inline'; frame-ancestors 'none'")],Json(result)).into_response()
}

fn router(service: Arc<Service>) -> Router {
    Router::new()
        .route("/api/{action}", post(api))
        .layer(DefaultBodyLimit::max(16 * 1024 * 1024))
        .with_state(service)
}

type Startup = std::result::Result<(), Box<dyn std::error::Error>>;

fn main() -> Startup {
    start(&env::args_os().skip(1).collect::<Vec<_>>())
}

fn start(args: &[OsString]) -> Startup {
    if let [command, rest @ ..] = args
        && command == "preview"
    {
        return preview::build(rest, &mut std::io::stdin().lock());
    }
    serve()
}

#[tokio::main]
async fn serve() -> Startup {
    let path = config("STATE").unwrap_or("data/state.json".into());
    let preview = var("PREVIEW") == "1";
    let private = !var("AV_LIBRARY").is_empty() || preview && var("AV_PREVIEW") == "1";
    let (service, rx) = Service::open(std::path::absolute(path)?, var("TOKEN"), preview, private)?;
    let listener =
        TcpListener::bind(config("MYMEDIA_BIND").unwrap_or("127.0.0.1:8879".into())).await?;
    eprintln!("订阅服务正在监听 {}", listener.local_addr()?);
    let mut terminate = signal::unix::signal(signal::unix::SignalKind::terminate())?;
    let worker = service.clone();
    let shutdown = service.clone();
    let handle = thread::spawn(move || {
        if preview {
            return;
        }
        while !worker.stopping() {
            if let Err(e) = worker.cycle() {
                eprintln!("订阅检查失败 · {e}")
            }
            let _ = rx.recv_timeout(Duration::from_secs(10));
        }
    });
    axum::serve(listener, router(service))
        .with_graceful_shutdown(async move {
            tokio::select! {_=signal::ctrl_c()=>{},_=terminate.recv()=>{}}
            shutdown.stopping.store(true, Ordering::Relaxed);
            let _ = shutdown.wake.try_send(());
        })
        .await?;
    handle.join().map_err(|_| "调度线程异常")?;
    Ok(())
}
