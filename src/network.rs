//! Public feeds use pinned DNS results. Credentials stay on the configured origin.
use crate::{Result, var};
use reqwest::{
    Url,
    blocking::{Client, ClientBuilder, RequestBuilder, Response},
    redirect::Policy,
};
use serde_json::Value;
use std::{
    collections::HashMap,
    io::Read,
    net::{IpAddr, SocketAddr, ToSocketAddrs},
    sync::{Arc, LazyLock, Mutex},
    time::{Duration, Instant},
};

// A host build denies provider I/O before URL parsing, DNS or transport selection.
const PROVIDER_ACCESS: Result<()> = if cfg!(feature = "peer-only") {
    Err("请通过订阅查询服务访问来源")
} else {
    Ok(())
};

static CLIENT: LazyLock<Client> = LazyLock::new(|| builder(12).build().expect("HTTP client"));
pub fn builder(timeout: u64) -> ClientBuilder {
    Client::builder()
        .no_proxy()
        .redirect(Policy::none())
        .user_agent("MediaSubscriptions/0.1 (https://github.com/guangl/my-media)")
        .connect_timeout(Duration::from_secs(4))
        .timeout(Duration::from_secs(timeout))
}
pub fn client() -> &'static Client {
    &CLIENT
}
fn public(addr: IpAddr) -> bool {
    match addr.to_canonical() {
        IpAddr::V4(a) => {
            let [x, y, z, _] = a.octets();
            !(a.is_loopback()
                || a.is_private()
                || a.is_documentation()
                || a.is_link_local()
                || x == 0
                || x >= 224
                || matches!(
                    (x, y, z),
                    (100, 64..=127, _) | (192, 0, 0) | (192, 88, 99) | (198, 18..=19, _)
                ))
        }
        IpAddr::V6(a) => {
            matches!(a.segments(), [0x2000..=0x3fff, ..])
                && !matches!(
                    a.segments(),
                    [0x2001, 0..=0x1ff | 0xdb8, ..] | [0x2002, ..] | [0x3fff, ..]
                )
        }
    }
}
pub fn fetch(address: &str) -> Result<Vec<u8>> {
    pinned_get(address, bytes)
}

fn pinned_get(address: &str, get: fn(RequestBuilder) -> Result<Vec<u8>>) -> Result<Vec<u8>> {
    PROVIDER_ACCESS?;
    let err = "仅支持公网 HTTPS";
    let u = Url::parse(address).map_err(|_| err)?;
    let host = u.host_str().ok_or(err)?;
    if u.scheme() != "https"
        || u.port_or_known_default() != Some(443)
        || !u.username().is_empty()
        || u.password().is_some()
    {
        return Err(err);
    }
    #[cfg(any(test, feature = "fixtures"))]
    if crate::support::mocking() {
        return get(client().get(u));
    }
    let ips: Vec<_> = (host, 443)
        .to_socket_addrs()
        .map_err(|_| "无法解析来源")?
        .collect();
    validate_addresses(&ips)?;
    let http = pinned(builder(12), host, &ips)?;
    get(http.get(u))
}
fn pinned(builder: ClientBuilder, host: &str, ips: &[SocketAddr]) -> Result<Client> {
    builder
        .resolve_to_addrs(host, ips)
        .build()
        .map_err(|_| "仅支持公网 HTTPS")
}
fn validate_addresses(ips: &[SocketAddr]) -> Result<()> {
    if ips.is_empty() || ips.iter().any(|a| !public(a.ip())) {
        return Err("拒绝非公网来源");
    }
    Ok(())
}
// Only public, idempotent reads opt in. Never replay downloader mutations,
// credentialed requests or a rate-limited response.
pub(crate) fn retry_read<T>(mut read: impl FnMut() -> Result<T>) -> Result<T> {
    match read() {
        Err(
            "无法解析来源"
            | "来源连接失败"
            | "来源请求超时"
            | "来源响应不完整"
            | "来源暂时不可用"
            | "来源 HTTP 502"
            | "来源 HTTP 503"
            | "来源 HTTP 504"
            | "Torrents.csv 无法连接索引服务"
            | "Torrents.csv 请求超时"
            | "Torrents.csv HTTP 502"
            | "Torrents.csv HTTP 503"
            | "Torrents.csv HTTP 504",
        ) => {
            std::thread::sleep(Duration::from_millis(200));
            read()
        }
        result => result,
    }
}

pub(crate) fn public_bytes(req: RequestBuilder) -> Result<Vec<u8>> {
    let mut response = public_response(req)?;
    match response.status().as_u16() {
        200..=299 => bounded(&mut response),
        302 => Err("来源 HTTP 302，拒绝重定向"),
        300..=399 => Err("来源重定向，未跟随"),
        403 => Err("来源 HTTP 403"),
        404 => Err("来源 HTTP 404"),
        429 => Err("来源 HTTP 429，已限流"),
        502 => Err("来源 HTTP 502"),
        503 => Err("来源 HTTP 503"),
        504 => Err("来源 HTTP 504"),
        _ => Err("来源请求失败"),
    }
}

pub(crate) fn public_feed(address: &str) -> Result<Vec<u8>> {
    retry_read(|| pinned_get(address, public_bytes))
}

// Share only allowlisted public torrent metadata. One lock per URL keeps
// unrelated lookups independent. Every caller must still verify the manifest.
type Manifest = Result<Arc<[u8]>>;
type Slot = Arc<Mutex<Option<(Instant, Manifest)>>>;
#[derive(Default)]
struct ManifestCache(Mutex<HashMap<String, Slot>>);
impl ManifestCache {
    fn read(&self, url: &str, load: impl FnOnce() -> Manifest) -> Manifest {
        let slot = {
            let mut entries = self.0.lock().unwrap();
            if entries.len() >= 16 && !entries.contains_key(url) {
                entries.retain(|_, v| {
                    Arc::strong_count(v) > 1
                        || v.lock()
                            .unwrap()
                            .as_ref()
                            .is_some_and(|(until, _)| *until > Instant::now())
                });
                if entries.len() >= 16 {
                    if let Some(key) = entries
                        .iter()
                        .find(|(_, v)| Arc::strong_count(v) == 1)
                        .map(|(k, _)| k.clone())
                    {
                        entries.remove(&key);
                    } else {
                        drop(entries);
                        return load();
                    }
                }
            }
            entries.entry(url.to_owned()).or_default().clone()
        };
        let mut cached = slot.lock().unwrap();
        if let Some((until, data)) = cached.as_ref()
            && *until > Instant::now()
        {
            return data.clone();
        }
        let data = load();
        let ttl = match &data {
            Ok(_) => 600,
            Err(
                "来源 HTTP 302，拒绝重定向"
                | "来源重定向，未跟随"
                | "来源 HTTP 404"
                | "来源 HTTP 429，已限流",
            ) => 60,
            Err(_) => 0,
        };
        *cached = (ttl > 0).then(|| (Instant::now() + Duration::from_secs(ttl), data.clone()));
        data
    }
}
pub(crate) fn manifest(url: &str) -> Manifest {
    static CACHE: LazyLock<ManifestCache> = LazyLock::new(ManifestCache::default);
    let load = || {
        let bytes = public_feed(url)?;
        if !bytes.starts_with(b"d") || !bytes.ends_with(b"e") {
            return Err("合集清单格式无效");
        }
        Ok(Arc::from(bytes))
    };
    #[cfg(any(test, feature = "fixtures"))]
    if crate::support::mocking() {
        return load();
    }
    CACHE.read(url, load)
}

pub fn send(req: RequestBuilder) -> Result<Response> {
    public_response(req).map_err(|e| match e {
        "来源请求超时" | "来源连接失败" => "来源暂时不可用",
        other => other,
    })
}
pub(crate) fn public_response(req: RequestBuilder) -> Result<Response> {
    PROVIDER_ACCESS?;
    #[cfg(any(test, feature = "fixtures"))]
    if !crate::support::runtime() {
        return crate::support::send(req);
    }
    req.send().map_err(|e| {
        if e.is_timeout() {
            "来源请求超时"
        } else if e.is_connect() {
            "来源连接失败"
        } else {
            "来源暂时不可用"
        }
    })
}
pub fn bytes(req: RequestBuilder) -> Result<Vec<u8>> {
    let mut response = send(req)?;
    if response.status() == 429 {
        return Err("请求过于频繁，请稍后再试");
    }
    if !response.status().is_success() {
        return Err("来源请求失败");
    }
    bounded(&mut response)
}
pub(crate) fn bounded(response: &mut dyn Read) -> Result<Vec<u8>> {
    let mut data = Vec::new();
    response
        .take(8388609)
        .read_to_end(&mut data)
        .map_err(|_| "来源响应不完整")?;
    if data.len() > 8388608 {
        return Err("响应超限");
    }
    Ok(data)
}
pub fn read(req: RequestBuilder) -> Result<Value> {
    serde_json::from_slice(&bytes(req)?).map_err(|_| "来源返回的资料格式无效")
}
pub fn text(req: RequestBuilder) -> Result<String> {
    String::from_utf8(bytes(req)?).map_err(|_| "来源内容无效")
}
pub fn tmdb(path: &str) -> RequestBuilder {
    let r = client()
        .get(format!("https://api.themoviedb.org/3/{path}"))
        .query(&[("language", "zh-CN")]);
    let key = var("TMDB_API_KEY");
    if key.len() == 32 && key.bytes().all(|x| x.is_ascii_hexdigit()) {
        r.query(&[("api_key", key)])
    } else {
        r.bearer_auth(key.trim_start_matches("Bearer "))
    }
}
#[cfg(any(test, feature = "fixtures"))]
#[path = "../tests/unit/network/tests.rs"]
pub mod tests;
