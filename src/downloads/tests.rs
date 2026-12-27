use super::{
    INVALID, Qb, completed, control, digest, guard_start, info_bytes, magnet, remote, report, skip,
    status, submission_url, task, torrent_hash,
};
use crate::{
    Result, Service, merge, now, s,
    support::{reply, with_env, with_http},
};
use axum::http::Response as Http;
use reqwest::blocking::Response;
use serde_json::{Value, json};
use std::{fs, path::Path, sync::Arc};

pub(crate) const HASH: &str = "abcdef0123456789abcdef0123456789abcdef01";
pub(crate) const SECOND: &str = "123456789abcdef0123456789abcdef012345678";
pub(crate) const TORRENT: &[u8] = b"d4:infod1:ai1eee";
pub(crate) fn raw(body: impl Into<Vec<u8>>) -> Result<Response> {
    Ok(Http::new(body.into()).into())
}
pub(crate) fn mounted(test: impl FnOnce(Arc<Service>, &Path)) {
    let temp = tempfile::tempdir().unwrap();
    let base = temp.path().canonicalize().unwrap();
    let roots = ["LIBRARY", "STAGE", "MOVIE_LIBRARY", "SERIES_LIBRARY"].map(|key| {
        let p = base.join(key);
        fs::create_dir(&p).unwrap();
        fs::write(p.join(".media-subscriptions-root"), "").unwrap();
        (key, p)
    });
    let mut env = roots
        .iter()
        .map(|(k, p)| (*k, p.to_str().unwrap()))
        .collect::<Vec<_>>();
    env.extend([
        ("QB_URL", "http://qb.invalid/"),
        ("QB_STAGE", "/stage/"),
        ("MIN_GIB", "0"),
    ]);
    with_env(&env, || {
        let (service, _rx) =
            Service::open(base.join("state"), "test".into(), false, false).unwrap();
        test(service, &base)
    })
}
pub(crate) fn local_task(tag: &str, hash: &str, state: &str) -> Value {
    json!({"tags":tag,"hash":hash,"save_path":format!("/stage/{tag}/"),"state":state,"progress":0,"dlspeed":0})
}

#[test]
fn rejects_ambiguous_magnets_and_corrupt_bencoding() {
    assert_eq!(digest(&HASH.to_uppercase()).as_deref(), Some(HASH));
    for invalid in ["0".repeat(40), "g".repeat(40), String::new()] {
        assert_eq!(digest(&invalid), None);
    }
    let base32 = "7".repeat(32);
    assert_eq!(
        magnet(&format!("magnet:?xt=urn:btih:{base32}")),
        Some("f".repeat(40))
    );
    for rhs in [
        "a".repeat(8200),
        format!("{HASH}&xt=urn:btih:{HASH}"),
        "8".repeat(32),
    ] {
        assert_eq!(magnet(&format!("magnet:?xt=urn:btih:{rhs}")), None);
    }
    assert_eq!(info_bytes(TORRENT), Some(b"d1:ai1ee".as_slice()));
    assert_eq!(info_bytes(b"d1:al2:okiee4:infodee"), None);
    assert_eq!(
        info_bytes(b"d1:al2:oki3ee4:infodee"),
        Some(b"de".as_slice())
    );
    for malformed in [
        b"x".as_slice(),
        b"d",
        b"dee",
        b"diee",
        b"d4:infoi1ee",
        b"d4:infode4:infodee",
        b"d1:ade",
        b"d1x",
        b"d1xe",
        b"d1:adixeee",
        b"d1:adee",
    ] {
        assert_eq!(info_bytes(malformed), None);
    }
    assert_eq!(skip(&[b'l'; 50], 0, 0), None);
    for invalid in [
        b"12345678901:x".as_slice(),
        b"i\xffe",
        b"11:n",
        b"!",
        b"diee",
    ] {
        assert_eq!(skip(invalid, 0, 0), None);
    }
}

#[test]
fn binds_task_to_single_safe_tag_remote_path_and_consistent_hash() {
    assert_eq!(remote("one"), "/downloads/media-subscriptions/one");
    with_env(&[("QB_STAGE", "/stage/")], || {
        let mut row = local_task("job", HASH, "pausedUP");
        row["tags"] = json!(" , other, job");
        let mut job = json!({"tag":"job","hash":HASH});
        assert_eq!(task(&[], &job), Ok(None));
        assert_eq!(task(std::slice::from_ref(&row), &job), Ok(Some(&row)));
        assert_eq!(task(&[row.clone(), row.clone()], &job), Err(INVALID));
        job["_expected"] = json!(SECOND);
        assert_eq!(task(std::slice::from_ref(&row), &job), Err(INVALID));
        job["hash"] = json!(SECOND);
        job["_expected"] = json!(HASH);
        assert_eq!(task(std::slice::from_ref(&row), &job), Err(INVALID));
        row["save_path"] = json!("/other/job");
        assert_eq!(
            task(&[row], &json!({"tag":"job","hash":HASH})),
            Err(INVALID)
        );
        assert_eq!(
            task(
                &[local_task("../job", HASH, "pausedUP")],
                &json!({"tag":"../job","hash":HASH})
            ),
            Err(INVALID)
        );
        for state in [
            "uploading",
            "stalledUP",
            "pausedUP",
            "stoppedUP",
            "forcedUP",
            "queuedUP",
            "error",
        ] {
            assert_eq!(
                completed(&json!({"progress":1,"state":state})),
                state != "error"
            );
        }
        assert!(!completed(&json!({"progress":0.9,"state":"uploading"})));
    })
}

#[test]
fn accepts_qb_login_variants_and_rejects_missing_or_failed_sessions() {
    assert_eq!(Qb::connect(1).err(), Some("下载器未配置"));
    with_env(
        &[
            ("QB_URL", "http://qb.invalid"),
            ("QB_USER", "u"),
            ("QB_PASSWORD", "p"),
        ],
        || {
            for (status, cookie, body, expected) in [
                (
                    204,
                    "QBT_SID_host=test; Secure",
                    "",
                    Some("QBT_SID_host=test"),
                ),
                (204, "SID=x", "", Some("SID=x")),
                (204, "SID=", "", None),
                (200, "other=x", "Ok.\n", Some("")),
                (200, "other=x", "Fails.", None),
                (401, "SID=y", "Ok.", None),
            ] {
                with_http(
                    move |req| {
                        assert_eq!(req.url().path(), "/api/v2/auth/login");
                        assert_eq!(
                            req.body().unwrap().as_bytes().unwrap(),
                            b"username=u&password=p"
                        );
                        Ok(Http::builder()
                            .status(status)
                            .header("set-cookie", "malformed")
                            .header("set-cookie", "unknown=y")
                            .header("set-cookie", cookie)
                            .body(body)
                            .unwrap()
                            .into())
                    },
                    || match expected {
                        Some(c) => assert_eq!(Qb::connect(1).unwrap().cookie, c),
                        None => assert_eq!(Qb::connect(1).err(), Some("下载器登录失败")),
                    },
                )
            }
            with_http(
                |_| Err("offline"),
                || assert_eq!(Qb::connect(1).err(), Some("下载器登录失败")),
            );
        },
    )
}

#[test]
fn caches_downloader_status_and_checks_responses() {
    mounted(|service, _| {
        with_env(&[("QB_URL", "")], || assert!(status(&service).is_null()));
        with_http(
            |req| match req.url().path() {
                "/api/v2/app/version" => raw(" v5.2.1 "),
                "/api/v2/torrents/info" => reply(
                    json!([{"state":"downloading"},{"state":"forcedDL"},{"state":"queuedDL"}]),
                ),
                path => panic!("{path}"),
            },
            || {
                assert_eq!(
                    status(&service),
                    json!({"version":"v5.2.1","connected":true,"total":3,"downloading":2})
                )
            },
        );
        with_http(
            |_| raw("invalid"),
            || {
                assert_eq!(status(&service)["connected"], true);
                service.downloader.lock().unwrap().0 = now() - 11;
                assert_eq!(status(&service), json!({"connected":false}));
                assert_eq!(report(), Err(INVALID));
            },
        );
        let qb = Qb::connect(1).unwrap();
        with_http(
            |_| reply(json!([42])),
            || assert_eq!(qb.tasks(), Err(INVALID)),
        );
        for state in ["connected", "firewalled", "disconnected"] {
            with_http(
                move |_| reply(json!({"connection_status":state})),
                || assert_eq!(qb.online(), state != "disconnected"),
            )
        }
    })
}

#[test]
fn protects_external_anime_tasks_unless_archival_evidence_is_complete() {
    mounted(|service, _| {
        let mut st = service.read();
        st["jobs"]["owned"] = json!({});
        let archived = json!({"save_path":"/data/番剧","category":"ani-rss","state":"missingFiles","progress":0,"added_on":1,"completion_on":2,"downloaded":10,"size":10,"completed":0,"dlspeed":0,"upspeed":0});
        let safe = json!([archived,{"save_path":"/data/番剧","tags":"owned"},{"save_path":"/data/番剧","progress":1},{"save_path":"/other"}]);
        with_http(move |_| reply(safe.clone()), || guard_start(&st).unwrap());
        for (key, bad) in [
            ("category", json!("other")),
            ("state", json!("pausedDL")),
            ("progress", json!(0.2)),
            ("added_on", json!(0)),
            ("completion_on", json!(0)),
            ("downloaded", json!(9)),
            ("size", json!(0)),
            ("upspeed", json!(1)),
        ] {
            let mut row = archived.clone();
            row[key] = bad;
            with_http(
                move |_| reply(json!([row])),
                || assert_eq!(guard_start(&st), Err("番剧目录仍有外部未完成任务"), "{key}"),
            );
        }
    })
}

#[test]
fn controls_only_owned_active_tasks_preserving_external_files() {
    mounted(|_, _| {
        let mut st = json!({"events":[],"shows":{"s":{"skip":[]}},"jobs":{"j":{"key":"s","tag":"j","n":2,"hash":HASH,"_watch":{},"_starting":true,"_swap":{"next":{"tag":"other"}}}}});
        assert!(control(&mut st, "retry", "missing").is_err());
        for field in ["_selecting", "_selectionFailed"] {
            st["jobs"]["j"][field] = json!(true);
            assert_eq!(
                control(&mut st, "startTask", "j"),
                Err("请先重新核对下载文件")
            );
            st["jobs"]["j"][field] = json!(false);
        }
        let task = local_task("j", HASH, "stalledDL");
        with_http(
            move |req| {
                if req.url().path().ends_with("/info") {
                    return reply(json!([task]));
                }
                assert!(matches!(
                    req.url().path(),
                    "/api/v2/torrents/start" | "/api/v2/torrents/stop" | "/api/v2/torrents/delete"
                ));
                assert_eq!(
                    req.body().unwrap().as_bytes().unwrap(),
                    format!("hashes={HASH}&deleteFiles=false").as_bytes()
                );
                raw("")
            },
            || {
                control(&mut st, "stop", "j").unwrap();
                assert_eq!(st["jobs"]["j"]["_manual"], true);
                assert!(st["jobs"]["j"]["_swap"].is_null());
                control(&mut st, "startTask", "j").unwrap();
                assert!(st["jobs"]["j"]["_manual"].is_null());
                control(&mut st, "retry", "j").unwrap();
                assert_eq!(st["jobs"]["j"]["state"], "等待下载器");
                control(&mut st, "deleteTask", "j").unwrap();
                assert_eq!(st["shows"]["s"]["skip"], json!([2]));
                assert!(control(&mut st, "stop", "j").is_err());
            },
        );
        with_http(
            |_| reply(json!([])),
            || {
                for skip in [json!([2]), Value::Null] {
                    st["shows"]["s"]["skip"] = skip.clone();
                    st["jobs"]["j"]["state"] = json!("异常");
                    assert!(control(&mut st, "retry", "j").is_err());
                    control(&mut st, "deleteTask", "j").unwrap();
                    assert_eq!(st["shows"]["s"]["skip"], skip);
                }
            },
        )
    })
}

#[test]
fn submits_only_new_torrents_and_persists_uncertain_add_results() {
    mounted(|service, _| {
        let qb = Qb::connect(1).unwrap();
        let mut st = service.read();
        let url = format!("magnet:?xt=urn:btih:{HASH}");
        let job = json!({"url":url});
        let duplicate = "下载器已有此版本或种子无效，请选择其他版本";
        assert_eq!(
            qb.submit(&service, &mut st, "s", job.clone(), &[json!({"hash":HASH})]),
            Err(duplicate)
        );
        for other in [json!({"url":url}), json!({"_expected":HASH})] {
            st["_upgrades"]["m"] = other;
            assert_eq!(
                qb.submit(&service, &mut st, "s", job.clone(), &[]),
                Err(duplicate)
            );
        }
        st["_upgrades"]["m"]["state"] = json!("完成");
        st["shows"]["s"]["kind"] = json!("anime");
        with_http(
            |req| {
                let body = std::str::from_utf8(req.body().unwrap().as_bytes().unwrap()).unwrap();
                assert!(body.contains("paused=false"));
                raw("Fails.")
            },
            || {
                assert_eq!(
                    qb.submit(&service, &mut st, "s", job, &[]),
                    Err("下载器拒绝任务")
                )
            },
        );
        let saved = service.read();
        let failed = saved["jobs"].as_object().unwrap().values().next().unwrap();
        assert_eq!(failed["state"], "异常");
        assert!(failed["error"].is_string());
        let upgrade = json!({"movieId":"m","url":format!("magnet:?xt=urn:btih:{SECOND}"),"_disc":true,"_file":{"size":1}});
        with_http(
            |req| {
                let body = std::str::from_utf8(req.body().unwrap().as_bytes().unwrap()).unwrap();
                assert!(body.contains("paused=true"));
                raw("Ok.")
            },
            || qb.submit(&service, &mut st, "m", upgrade, &[]).unwrap(),
        );
        assert_eq!(st["_upgrades"]["m"]["_selecting"], true);
        assert!(s(&st["_upgrades"]["m"]["tag"]).starts_with("upgrade-"));
        let mut movie = json!({"url":"https://files.invalid/test"});
        st["shows"]["s"]["kind"] = json!("movie");
        with_http(
            |req| {
                if req.url().host_str() == Some("files.invalid") {
                    raw(TORRENT)
                } else {
                    assert!(
                        req.headers()["content-type"]
                            .to_str()
                            .unwrap()
                            .starts_with("multipart/form-data")
                    );
                    raw("Ok.")
                }
            },
            || {
                qb.submit(&service, &mut st, "s", movie.clone(), &[])
                    .unwrap()
            },
        );
        assert!(
            st["jobs"]
                .as_object()
                .unwrap()
                .values()
                .any(|j| j["kind"] == "movie"
                    && j["_expected"] == torrent_hash(TORRENT).unwrap()
                    && j["state"] == "等待下载器确认")
        );
        movie["_file"] = json!({});
        assert_eq!(
            qb.submit(&service, &mut st, "s", movie, &[]),
            Err("无法核实公开档案")
        );
    })
}

#[test]
fn validates_public_trackers_before_adding_to_magnets() {
    let raw = format!("magnet:?xt=urn:btih:{HASH}");
    let mut j = json!({"url":raw,"kind":"anime"});
    assert_eq!(submission_url(&j, "bad"), Ok(raw.clone()));
    j["kind"] = json!("series");
    assert_eq!(submission_url(&j, " "), Ok(raw.clone()));
    let first = "udp://tracker.example:80/announce";
    let second = "https://other.example/announce";
    let url = submission_url(&j, &format!("{first} {second} {first}")).unwrap();
    assert_eq!(url.matches("&tr=").count(), 2);
    assert_eq!(magnet(&url).as_deref(), Some(HASH));
    let many = (0..9)
        .map(|i| format!("https://host{i}.example/announce"))
        .collect::<Vec<_>>()
        .join(" ");
    for bad in [
        "bad",
        "udp://tracker.example/announce",
        "https://host.local/announce",
        "https://127.0.0.1/announce",
        "mailto:bad",
        &many,
        &"x".repeat(2049),
    ] {
        assert!(submission_url(&j, bad).is_err(), "{bad}");
    }
    for url in ["https://invalid.example", "not a link"] {
        merge(&mut j, json!({"url":url,"kind":"movie"}));
        assert!(submission_url(&j, first).is_err());
    }
}

#[test]
fn fails_closed_on_bad_client_configuration_or_action_error() {
    mounted(|_, _| {
        let builder = crate::network::builder(1).user_agent("bad\nvalue");
        assert_eq!(Qb::connect_with(builder).err(), Some("下载器连接失败"));
        let qb = Qb::connect(1).unwrap();
        with_http(
            |req| {
                let body = std::str::from_utf8(req.body().unwrap().as_bytes().unwrap()).unwrap();
                assert!(body.contains("paused=true"));
                raw("Ok.")
            },
            || {
                qb.add(
                    &json!({"url":format!("magnet:?xt=urn:btih:{HASH}"),"tag":"new"}),
                    None,
                    true,
                )
                .unwrap()
            },
        );
        let mut st = json!({"jobs":{"j":{"tag":"j","hash":HASH}}});
        with_http(
            |req| {
                if req.url().path().ends_with("/info") {
                    reply(json!([local_task("j", HASH, "stalledDL")]))
                } else {
                    Err("disconnected")
                }
            },
            || {
                assert_eq!(control(&mut st, "stop", "j"), Err("disconnected"));
                assert!(st["jobs"]["j"]["_manual"].is_null());
            },
        );
    })
}
