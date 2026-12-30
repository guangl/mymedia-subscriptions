use super::{ManifestCache, client, fetch, public, public_feed, text, tmdb, validate_addresses};
use crate::support::{with_env, with_http};
use axum::http::Response;
use std::sync::Arc;

#[cfg_attr(test, test)]
pub fn rejects_private_reserved_and_mixed_dns_answers() {
    for ip in [
        "127.1.0.2",
        "10.1.2.3",
        "192.0.2.1",
        "169.254.1.1",
        "0.1.2.3",
        "224.1.1.1",
        "100.64.1.2",
        "192.0.0.1",
        "192.88.99.2",
        "198.19.0.1",
        "::ffff:127.0.0.1",
        "::1",
        "2001:db8::1",
        "2002::1",
        "3fff::1",
    ] {
        assert!(!public(ip.parse().unwrap()), "{ip}");
    }
    assert!(public("2606:4700:4700::1111".parse().unwrap()));
    assert!(validate_addresses(&[]).is_err());
    assert!(
        validate_addresses(&[
            "1.1.1.1:443".parse().unwrap(),
            "127.0.0.1:443".parse().unwrap()
        ])
        .is_err()
    );
    for address in [
        "https://host:444",
        "https://user@host",
        "https://:pass@host",
        "http://host",
        "not a url",
    ] {
        assert_eq!(fetch(address), Err("仅支持公网 HTTPS"));
    }
    assert_eq!(fetch("https://127.0.0.1"), Err("拒绝非公网来源"));
    assert_eq!(fetch("https://1.1.1.1"), Err("测试禁止外部网络请求"));
}

#[cfg_attr(test, test)]
pub fn rejects_rate_limits_redirects_oversized_and_invalid_content() {
    for (code, data, err) in [
        (429, vec![], "请求过于频繁，请稍后再试"),
        (302, vec![], "来源请求失败"),
        (200, vec![0; 8388609], "响应超限"),
        (200, vec![255], "来源内容无效"),
    ] {
        with_http(
            move |_| {
                Ok(Response::builder()
                    .status(code)
                    .body(data.clone())
                    .unwrap()
                    .into())
            },
            || {
                assert_eq!(text(client().get("https://example.org")), Err(err));
            },
        );
    }
}

#[cfg_attr(test, test)]
pub fn tmdb_authorization_uses_the_configured_key_format() {
    for key in ["a".repeat(32), "g".repeat(32), "Bearer token".to_string()] {
        let request = with_env(&[("TMDB_API_KEY", &key)], || {
            tmdb("search/movie").build().unwrap()
        });
        assert_eq!(
            request.url().query().unwrap().contains("api_key="),
            key.starts_with('a')
        );
        assert_eq!(
            request.headers().contains_key("authorization"),
            !key.starts_with('a')
        );
    }
}

#[cfg_attr(test, test)]
pub fn surfaces_client_configuration_and_transport_errors() {
    assert_eq!(
        fetch(&format!("https://{}.invalid", "x".repeat(300))),
        Err("无法解析来源")
    );
    let invalid = super::builder(1).user_agent("bad\nvalue");
    assert_eq!(
        super::pinned(invalid, "public.invalid", &[]).unwrap_err(),
        "仅支持公网 HTTPS"
    );
    let temp = tempfile::tempdir().unwrap();
    assert_eq!(
        super::bounded(&mut std::fs::File::open(temp.path()).unwrap()),
        Err("来源响应不完整")
    );
}

#[cfg_attr(test, test)]
pub fn public_reads_retry_transient_failures_once_and_stop_at_redirects() {
    for (status, expected) in [
        (503, Ok(vec![1])),
        (302, Err("来源 HTTP 302，拒绝重定向")),
        (429, Err("来源 HTTP 429，已限流")),
    ] {
        let mut count = 0;
        with_http(
            move |_| {
                count += 1;
                assert!(count <= 2);
                Ok(Response::builder()
                    .status(if count == 1 { status } else { 200 })
                    .body(vec![1_u8])
                    .unwrap()
                    .into())
            },
            || assert_eq!(public_feed("https://example.org/test"), expected),
        );
    }
    let cache = ManifestCache::default();
    assert!(cache.read("a", || Err("来源请求超时")).is_err());
    let data = cache.read("a", || Ok(Arc::from([1]))).unwrap();
    assert!(Arc::ptr_eq(&data, &cache.read("a", || panic!()).unwrap()));
    assert!(cache.read("b", || Err("来源 HTTP 404")).is_err());
    assert_eq!(cache.read("b", || panic!()), Err("来源 HTTP 404"));
}
