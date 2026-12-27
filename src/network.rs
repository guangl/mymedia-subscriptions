//! Public feeds use pinned DNS results. Credentials stay on the configured origin.
use crate::{Result, var};
use reqwest::{
    Url,
    blocking::{Client, ClientBuilder, RequestBuilder, Response},
    redirect::Policy,
};
use serde_json::Value;
use std::{
    io::Read,
    net::{IpAddr, SocketAddr, ToSocketAddrs},
    sync::LazyLock,
    time::Duration,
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
    #[cfg(test)]
    if crate::support::mocking() {
        return bytes(client().get(u));
    }
    let ips: Vec<_> = (host, 443)
        .to_socket_addrs()
        .map_err(|_| "无法解析来源")?
        .collect();
    validate_addresses(&ips)?;
    let http = pinned(builder(12), host, &ips)?;
    bytes(http.get(u))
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
pub fn send(req: RequestBuilder) -> Result<Response> {
    #[cfg(test)]
    if !crate::support::runtime() {
        return crate::support::send(req);
    }
    req.send().map_err(|_| "来源暂时不可用")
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
fn bounded(response: &mut dyn Read) -> Result<Vec<u8>> {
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
pub fn remote(action: &str, b: &Value) -> Result<Value> {
    let url = var("MYMEDIA_METADATA_URL");
    let token = var("MYMEDIA_METADATA_TOKEN");
    if token.is_empty()
        || !Url::parse(&url).is_ok_and(|u| {
            matches!(u.scheme(), "https" | "http")
                && u.username().is_empty()
                && u.password().is_none()
                && u.path() == "/"
                && u.query().is_none()
                && u.fragment().is_none()
        })
    {
        return Err("请检查元数据服务地址和令牌");
    }
    read(
        client()
            .post(format!("{}/v1/{action}", url.trim_end_matches('/')))
            .bearer_auth(token)
            .json(b),
    )
}
pub fn lookup(op: Value, req: RequestBuilder) -> Result<Value> {
    if var("MYMEDIA_METADATA_URL").is_empty() {
        read(req)
    } else {
        remote("subscriptions", &op)
    }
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
pub fn notify(message: &str) -> Result<()> {
    let mut req = client().post(var("WEBHOOK"));
    let auth = var("WEBHOOK_AUTHORIZATION");
    if !auth.is_empty() {
        req = req.header("Authorization", auth)
    }
    let tag = var("WEBHOOK_TAG");
    let mut payload = serde_json::json!({"title":"订阅服务","body":message});
    if tag.is_empty() {
        payload["text"] = message.into()
    } else {
        if tag.trim().is_empty() || tag.chars().any(char::is_control) {
            return Err("通知分组无效");
        }
        payload["tag"] = tag.into();
        payload["type"] = "info".into()
    }
    bytes(req.json(&payload)).map(|_| ())
}

#[cfg(test)]
mod tests;
