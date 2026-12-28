use super::{client, fetch, notify, public, remote, text, tmdb, validate_addresses};
use crate::support::{reply, with_env, with_http};
use axum::http::Response;
use serde_json::{Value, json};

#[test]
fn rejects_private_reserved_and_mixed_dns_answers() {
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

#[test]
fn rejects_rate_limits_redirects_oversized_and_invalid_content() {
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

#[test]
fn validates_metadata_origin_before_authorizing() {
    let check = || {
        assert_eq!(
            remote("search", &Value::Null),
            Err("请检查元数据服务地址和令牌")
        )
    };
    check();
    assert!(remote("unknown", &Value::Null).is_err());
    with_env(
        &[
            ("MYMEDIA_METADATA_TOKEN", "demo"),
            ("MYMEDIA_METADATA_URL", "https://fixture.invalid"),
        ],
        || {
            for envelope in [json!({}), json!({"resultJson":"invalid"})] {
                with_http(
                    move |_| reply(envelope.clone()),
                    || assert_eq!(remote("search", &Value::Null), Err("元数据响应无效")),
                );
            }
        },
    );
    for url in [
        "ftp://host",
        "https://user@host",
        "https://:pass@host",
        "https://host/path",
        "https://host/?x",
        "https://host/#x",
    ] {
        with_env(
            &[
                ("MYMEDIA_METADATA_TOKEN", "demo"),
                ("MYMEDIA_METADATA_URL", url),
            ],
            check,
        );
    }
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

#[test]
fn webhook_checks_tag_and_forwards_configured_credentials() {
    with_env(&[("WEBHOOK", "https://example.org")], || {
        for tag in ["  ", "a\nb"] {
            with_env(&[("WEBHOOK_TAG", tag)], || {
                assert_eq!(notify("ok"), Err("通知分组无效"))
            });
        }
        for tagged in [false, true] {
            let options = if tagged {
                vec![
                    ("WEBHOOK_TAG", "notify"),
                    ("WEBHOOK_AUTHORIZATION", "Bearer test"),
                ]
            } else {
                vec![]
            };
            with_env(&options, || {
                with_http(
                    move |r| {
                        let body: Value =
                            serde_json::from_slice(r.body().unwrap().as_bytes().unwrap()).unwrap();
                        assert_eq!(body["body"], "ok");
                        if tagged {
                            assert_eq!(body["tag"], "notify");
                            assert_eq!(r.headers()["authorization"], "Bearer test");
                        } else {
                            assert_eq!(body["text"], "ok");
                            assert!(!r.headers().contains_key("authorization"));
                        }
                        reply(json!({}))
                    },
                    || notify("ok").unwrap(),
                )
            });
        }
    });
}

#[test]
fn surfaces_client_configuration_and_transport_errors() {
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
