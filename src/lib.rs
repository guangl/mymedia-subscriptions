//! Independent subscription service. Keep state readers off the writer queue.
use axum::{
    Router,
    extract::Request,
    http::{HeaderValue, header},
    middleware::{self, Next},
    response::Response as HttpResponse,
};
use connectrpc::{ConnectError, Limits, RequestContext, Response, ServiceRequest, ServiceResult};
pub use downloads::Transfer;
use media_organizer_core::intake;
use mymedia::subscriptions::v1::{ExecuteRequest, ExecuteResponse, SubscriptionsService};
pub use scheduler::{Offer, Round};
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

connectrpc::include_generated!();
mod anime;
mod archive;
mod catalog;
mod collection;
mod commands;
mod delivery;
mod downloads;
mod feeds;
mod migration;
mod model;
mod network;
mod people;
mod playback;
mod preview;
mod quality;
mod recovery;
mod releases;
mod removal;
mod scheduler;
mod season_packs;
mod snapshot;
#[cfg(test)]
#[path = "../tests/unit/support/tests.rs"]
mod support;
#[cfg(test)]
#[path = "../tests/unit/tests.rs"]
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

pub type Organizer = for<'a> fn(
    &intake::Work<'_>,
    &FilePath,
    i64,
    &FilePath,
    Vec<&'a FilePath>,
) -> Result<intake::Plan<'a>>;

type Relocated = dyn Fn(&Value) -> Result<bool> + Send + Sync;
pub struct Service {
    relocated: Box<Relocated>,
    organizer: Organizer,
    download: fn(Transfer<'_>) -> Result<()>,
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
    /// The host owns the exclusive state lock and drives each phase itself.
    pub fn hosted(
        path: PathBuf,
        organizer: Organizer,
        download: fn(Transfer<'_>) -> Result<()>,
        relocated: impl Fn(&Value) -> Result<bool> + Send + Sync + 'static,
    ) -> Result<(Arc<Self>, mpsc::Receiver<()>)> {
        let (mut service, rx) = Self::open(path, String::new(), false, false)?;
        let engine = Arc::get_mut(&mut service).unwrap();
        engine.organizer = organizer;
        engine.download = download;
        engine.relocated = Box::new(relocated);
        Ok((service, rx))
    }

    pub fn saved_details(&self, show: &Value) -> Option<Value> {
        let state = self.state.read().ok()?;
        let identity = subscription_core::identity(show);
        let (key, _) = entries(&state["shows"])
            .find(|(_, v)| v["kind"] != "av" && subscription_core::identity(v) == identity)?;
        state["_metadata"].get(key).cloned()
    }

    pub fn shutdown(&self) {
        self.stopping.store(true, Ordering::Relaxed);
        let _ = self.wake.try_send(());
    }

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
                migration::park(&mut state)?;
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
                relocated: Box::new(|_| Ok(false)),
                download: |transfer| match transfer.try_xunlei()? {
                    Some(request) => request.qbittorrent(),
                    None => Ok(()),
                },
                organizer: |work, root, n, source, subs| work.organize(root, n, source, subs),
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
    pub fn stopping(&self) -> bool {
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

struct Gateway(Arc<Service>);
impl Gateway {
    async fn dispatch(
        &self,
        action: String,
        parameters: &str,
    ) -> std::result::Result<Value, ConnectError> {
        let Ok(body @ Value::Object(_)) = serde_json::from_str(parameters) else {
            return Err(ConnectError::invalid_argument("订阅参数必须为对象"));
        };
        let service = self.0.clone();
        spawn_blocking(move || service.command(&action, &body))
            .await
            .map_err(|_| ConnectError::internal("订阅操作失败"))?
            .map_err(ConnectError::invalid_argument)
    }
}

#[allow(refining_impl_trait)]
impl SubscriptionsService for Gateway {
    async fn execute(
        &self,
        ctx: RequestContext,
        r: ServiceRequest<'_, ExecuteRequest>,
    ) -> ServiceResult<ExecuteResponse> {
        let auth = ctx
            .header("authorization")
            .map(|h| h.as_bytes())
            .unwrap_or_default();
        if self.0.token.chars().count() < 16
            || !bool::from(auth.ct_eq(format!("Bearer {}", self.0.token).as_bytes()))
        {
            return Err(ConnectError::unauthenticated("请输入至少 16 位的服务令牌"));
        }
        let query = r.to_owned_message();
        let result = self.dispatch(query.action, &query.parameters_json).await?;
        Response::ok(ExecuteResponse {
            result_json: result.to_string(),
            ..Default::default()
        })
    }
}

async fn prevent_cache(req: Request, next: Next) -> HttpResponse {
    let mut reply = next.run(req).await;
    reply
        .headers_mut()
        .insert(header::CACHE_CONTROL, HeaderValue::from_static("no-store"));
    reply
}

fn router(service: Arc<Service>) -> Router {
    let limit = 16 * 1024 * 1024;
    let rpc = connectrpc::Router::new()
        .add_service(Arc::new(Gateway(service)))
        .with_route_limits(
            "/mymedia.subscriptions.v1.SubscriptionsService/Execute",
            Limits::default()
                .with_max_request_body_size(limit)
                .with_max_message_size(limit),
        )
        .into_axum_service();
    Router::new()
        .route_service(
            "/mymedia.subscriptions.v1.SubscriptionsService/{method}",
            rpc,
        )
        .layer(middleware::from_fn(prevent_cache))
}

type Startup = std::result::Result<(), Box<dyn std::error::Error>>;

pub fn main() -> Startup {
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

fn worker_enabled(preview: bool) -> bool {
    !preview && (!var("QB_URL").is_empty() || var("XUNLEI_PRIMARY") == "1")
}
fn report_cycle(outcome: Result<()>) {
    if let Err(e) = outcome {
        eprintln!("订阅检查失败 · {e}")
    }
}

#[tokio::main]
async fn serve() -> Startup {
    let path = config("STATE").unwrap_or("data/state.json".into());
    let preview = var("PREVIEW") == "1";
    let (service, rx) = Service::open(std::path::absolute(path)?, var("TOKEN"), preview, false)?;
    let listener =
        TcpListener::bind(config("MYMEDIA_BIND").unwrap_or("127.0.0.1:8879".into())).await?;
    eprintln!("订阅服务正在监听 {}", listener.local_addr()?);
    let mut terminate = signal::unix::signal(signal::unix::SignalKind::terminate())?;
    let worker = service.clone();
    let shutdown = service.clone();
    let handle = thread::spawn(move || {
        if !worker_enabled(preview) {
            return;
        }
        while !worker.stopping() {
            report_cycle(worker.cycle());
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
