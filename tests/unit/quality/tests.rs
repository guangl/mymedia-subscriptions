use super::{
    best_version, check_space, command, describe, finish, label, plan, public, record, safe,
    snapshot, target, update, verify_replacement,
};
use crate::{
    Result, Service,
    delivery::identity,
    entries, merge, now, num, rows, s,
    support::{reply, with_env, with_http},
};
use rustix::fs::StatVfs;
use serde_json::{Value, json};
use std::{fs, os::unix::fs::MetadataExt, path::Path, process::Command, sync::Arc};
use tempfile::TempDir;

// Keep the real statvfs error path while giving simulated downloads a
// deterministic volume. Parallel builds can consume the host's 10% reserve.
pub(super) fn statvfs(path: &Path) -> rustix::io::Result<StatVfs> {
    let mut disk = rustix::fs::statvfs(path)?;
    if crate::support::config("TEST_QUALITY_DISK").is_ok() {
        disk.f_blocks = (100_u64 << 30) / disk.f_frsize;
        disk.f_bavail = disk.f_blocks / 2;
    }
    Ok(disk)
}

fn service(dir: &TempDir) -> Arc<Service> {
    Service::open(
        dir.path().join("quality.json"),
        "test-secret-0123456".into(),
        false,
        true,
    )
    .unwrap()
    .0
}

#[test]
fn snapshot_prioritizes_active_jobs_over_manual_and_recent_entries() {
    let mut out = json!({});
    snapshot(&json!({}), &mut out);
    assert_eq!(out, json!({}));
    let st = json!({
        "_upgrades":{"a":{"movieId":"a","tag":"task","phase":"确认","state":"等待","url":"secret"}},
        "_quality":{"manual":{"a":"A","b":"B"},"month":"2026-03","checked":3,"remaining":["a","b","c"],"later":{"c":true},
            "recent":[{"movieId":"a"},{"movieId":"b"},{"movieId":"c"}]}
    });
    snapshot(&st, &mut out);
    assert_eq!(
        out["upgrades"][0],
        json!({"movieId":"a","tag":"task","state":"确认"})
    );
    assert_eq!(out["upgrades"][1]["state"], "排队检查");
    assert_eq!(out["upgrades"][2]["movieId"], "c");
    assert_eq!(rows(&out["upgrades"]).len(), 3);
    assert_eq!(
        out["qualityScan"],
        json!({"month":"2026-03","checked":5,"pending":2,"total":6,"failed":0,"upgraded":0})
    );
    assert_eq!(public(&json!({"state":"等待"})), json!({"state":"等待"}));
}

#[test]
fn monthly_plan_prioritizes_due_jobs_and_defers_conflicting_checks() {
    let mut st = json!({"live":false});
    let month = json!({"month":"2026-06"});
    assert_eq!(plan(&mut st, &month).unwrap(), json!({}));
    st["live"] = json!(true);
    assert_eq!(plan(&mut st, &month).unwrap()["due"], true);
    assert!(plan(&mut st, &json!({"month":"2026-06","ids":1})).is_err());
    assert_eq!(
        plan(
            &mut st,
            &json!({"month":"2026-06","ids":["a","a","b",null,"c"]})
        )
        .unwrap()["itemId"],
        "a"
    );
    assert_eq!(st["_quality"]["remaining"], json!(["a", "b", "c"]));
    st["_upgrades"]["a"] = json!({});
    st["_quality"]["manual"] = json!({"b":"B"});
    assert_eq!(plan(&mut st, &month).unwrap()["itemId"], "a");
    st["_quality"]["retry"]["a"] = json!(now() + 600);
    assert_eq!(plan(&mut st, &month).unwrap()["itemId"], "b");
    st["_quality"]["later"]["b"] = json!(true);
    assert_eq!(plan(&mut st, &month).unwrap()["itemId"], "c");
    st["_quality"]["retry"]["c"] = json!(now() + 600);
    assert_eq!(plan(&mut st, &json!({})).unwrap(), json!({}));
    finish(&mut st, "a", "未找到更优版本", false);
    assert_eq!(plan(&mut st, &month).unwrap()["itemId"], "b");
    assert_eq!(st["_quality"]["failed"], 0);
    merge(
        &mut st["_quality"],
        json!({"owner":"b","release":"B 2160p","active":"B"}),
    );
    finish(&mut st, "b", "已升级", true);
    assert_eq!(st["_quality"]["recent"][0]["version"]["title"], "B 2160p");
    assert!(st["_quality"]["owner"].is_null());
    finish(&mut st, "c", "文件不可用", false);
    assert_eq!(st["_quality"]["checked"], 3);
    assert_eq!(st["_quality"]["failed"], 1);
    assert_eq!(st["_quality"]["upgraded"], 1);
    assert_eq!(st["_quality"]["remaining"], json!([]));
    assert_eq!(rows(&st["_quality"]["recent"]).len(), 2);
    finish(&mut st, "b", "已升级", true);
    assert_eq!(rows(&st["_quality"]["recent"]).len(), 2);
}

#[test]
fn command_handles_paused_missing_queued_busy_and_failed_targets() {
    let dir = TempDir::new().unwrap();
    let app = service(&dir);
    let mut st = app.read();
    let mut b = json!({"_movie":{"itemId":"k","title":"Demo"},"op":"upgrade"});
    assert_eq!(command(&app, &mut st, &b).unwrap_err(), "调度已暂停");
    st["live"] = json!(true);
    assert!(command(&app, &mut st, &json!({"op":"upgrade"})).is_err());
    assert_eq!(
        command(&app, &mut st, &json!({"op":"plan"})).unwrap(),
        json!({})
    );
    let advance = json!({"op":"advance","_movie":b["_movie"]});
    assert_eq!(command(&app, &mut st, &advance).unwrap(), json!({}));
    assert_eq!(command(&app, &mut st, &b).unwrap()["queued"], true);
    assert_eq!(st["_quality"]["manual"]["k"], "Demo");
    assert_eq!(
        command(&app, &mut st, &advance).unwrap()["reason"],
        "资源检查失败"
    );
    st["_quality"]["remaining"] = json!(["k"]);
    assert_eq!(
        command(&app, &mut st, &advance).unwrap()["reason"],
        "资源检查失败"
    );
    st["_upgrades"]["k"] = json!({});
    command(&app, &mut st, &b).unwrap();
    assert!(st["_quality"]["manual"]["k"].is_null());
    assert_eq!(command(&app, &mut st, &advance).unwrap()["waiting"], true);
    assert!(num(&st["_quality"]["retry"]["k"]) > now());
    b = json!({"op":"defer","itemId":"k","busy":true});
    command(&app, &mut st, &b).unwrap();
    assert!(num(&st["_quality"]["retry"]["k"]) > now() + 500);
    b["busy"] = json!(false);
    assert_eq!(command(&app, &mut st, &b).unwrap()["reason"], "文件不可用");
}

#[test]
fn describes_release_attributes_and_prefers_seeded_compatible_upgrades() {
    let current = json!({"duration":10,"height":720,"size":100,"codec":"AVC"});
    let version = describe(
        &json!({"title":"Demo 1080p WEB-DL HEVC HDR 10bit TrueHD Atmos 简中","size":500,"seeders":1}),
        &current,
        "Demo",
    );
    assert_eq!(version["bitrate"], 400);
    assert_eq!(version["medium"], "WEB-DL");
    assert_eq!(version["codec"], "HEVC");
    assert_eq!(version["color"], "HDR");
    assert_eq!(version["depth"], "10 bit");
    assert_eq!(version["audio"], "TRUEHD / ATMOS");
    assert_eq!(version["subtitles"], "简中");
    let mut candidates = vec![
        json!({"height":1080,"seeders":0}),
        json!({"height":480,"seeders":9}),
        json!({"height":720,"size":134,"codec":"AVC"}),
        json!({"height":720,"size":135,"codec":"HEVC"}),
    ];
    assert!(best_version(&candidates, &current).is_none());
    candidates.push(json!({"height":720,"size":135,"codec":"AVC"}));
    assert_eq!(best_version(&candidates, &current).unwrap()["codec"], "AVC");
    assert_eq!(
        best_version(
            &candidates,
            &json!({"height":720,"size":100,"codec":"H264"})
        )
        .unwrap()["codec"],
        "AVC"
    );
    assert!(best_version(&candidates, &json!({"height":720,"size":100})).is_none());
    candidates.push(json!({"height":720,"size":135,"codec":"AVC","subtitles":"简中"}));
    assert_eq!(
        best_version(&candidates, &current).unwrap()["subtitles"],
        "简中"
    );
    candidates.push(json!({"height":720,"size":135,"medium":"蓝光"}));
    assert_eq!(
        best_version(&candidates, &current).unwrap()["medium"],
        "蓝光"
    );
    candidates.push(version);
    candidates.push(json!({"height":1080,"medium":"BDRemux"}));
    assert_eq!(
        best_version(&candidates, &current).unwrap()["medium"],
        "BDRemux"
    );
}

#[test]
fn automatic_checks_reject_track_color_and_bitrate_regressions() {
    let old = json!({"width":1920,"height":1080,"duration":100,"channels":6,"languages":["und","eng"],"color":"HDR PQ","chinese":true,"codec":"AVC","bitrate":100});
    let mut good = old.clone();
    good["bitrate"] = json!(135);
    let empty = json!({});
    assert!(safe(&old, &good, &empty, &empty, true).is_ok());
    for patch in [
        json!({"duration":102}),
        json!({"width":1280}),
        json!({"height":720}),
    ] {
        let mut new = good.clone();
        merge(&mut new, patch);
        assert!(safe(&old, &new, &empty, &empty, false).is_err());
    }
    for patch in [
        json!({"color":"SDR"}),
        json!({"channels":2}),
        json!({"languages":["deu"]}),
        json!({"chinese":false}),
        json!({"bitrate":134}),
        json!({"codec":"HEVC"}),
    ] {
        let mut new = good.clone();
        merge(&mut new, patch);
        assert!(safe(&old, &new, &empty, &empty, true).is_err());
        assert!(safe(&old, &new, &empty, &empty, false).is_ok());
    }
    good["codec"] = json!("HEVC");
    assert!(
        safe(
            &old,
            &good,
            &empty,
            &json!({"version":{"medium":"BDRemux"}}),
            true
        )
        .is_ok()
    );
    let mut old = old;
    merge(&mut old, json!({"color":"SDR","chinese":false}));
    merge(&mut good, json!({"height":2160,"chinese":false}));
    assert!(safe(&old, &good, &json!({"chinese":true}), &empty, true).is_err());
    assert!(safe(&old, &good, &empty, &empty, true).is_ok());
}

#[test]
fn revisions_change_only_matching_history_and_restore_the_previous_revision() {
    let mut st = json!({"history":{"ignored":false,"show":{"a":{"device":1,"identity":[2,3,4]},"b":{"device":1,"identity":[2,3,5]},"c":{"device":7,"identity":[2,3,4]}}}});
    let base = st["history"].clone();
    let old = json!([1, 2, 3, 4]);
    let new = json!([5, 6, 7, 8]);
    record(&mut st, "k", &old, new.clone(), "tag", false);
    assert_eq!(
        st["history"]["show"]["a"],
        json!({"device":5,"identity":[6,7,8]})
    );
    for k in ["b", "c"] {
        assert_eq!(st["history"]["show"][k], base["show"][k]);
    }
    assert_eq!(st["_revisions"]["k"][0]["tag"], "tag");
    record(&mut st, "k", &new, old, "tag", true);
    assert_eq!(st["history"], base);
    assert_eq!(st["_revisions"]["k"], json!([]));
}

fn fingerprint(file: &Path) -> String {
    let m = file.metadata().unwrap();
    format!(
        "{}:{}:{}:{}:{}",
        m.dev(),
        m.ino(),
        m.size(),
        m.mtime(),
        m.mtime_nsec()
    )
}

fn video(path: &Path, size: &str) {
    let status = Command::new("ffmpeg")
        .args([
            "-v",
            "error",
            "-nostdin",
            "-f",
            "lavfi",
            "-i",
            &format!("color=c=teal:s={size}:r=5:d=0.4"),
            "-f",
            "lavfi",
            "-i",
            "anullsrc=r=48000:cl=stereo:d=0.4",
            "-c:v",
            "mpeg4",
            "-threads",
            "1",
            "-c:a",
            "aac",
        ])
        .arg(path)
        .status()
        .unwrap();
    assert!(status.success());
}

fn with_media(test: impl FnOnce(&Service, &Path, Value)) {
    let dir = TempDir::new().unwrap();
    let root = dir.path().canonicalize().unwrap();
    let app = service(&dir);
    let mount = |name: &str| {
        let path = root.join(name);
        fs::create_dir(&path).unwrap();
        fs::write(path.join(".media-subscriptions-root"), "").unwrap();
        path.to_str().unwrap().to_string()
    };
    let env = [
        ("LIBRARY", mount("anime")),
        ("STAGE", mount("stage")),
        ("MOVIE_LIBRARY", mount("movie")),
        ("SERIES_LIBRARY", mount("series")),
        ("AV_LIBRARY", mount(".private-video")),
        ("MIN_GIB", "0".into()),
        ("TEST_QUALITY_DISK", "1".into()),
        ("QB_URL", "http://localhost:8080".into()),
        ("QB_STAGE", "/stage".into()),
    ];
    let file = root.join("movie/Demo.mkv");
    video(&file, "128x72");
    let item = json!({"itemId":"k","kind":"movie","title":"Demo","relative":"Demo.mkv","ref":"tmdb:1","year":"2020","fingerprint":fingerprint(&file)});
    with_env(
        &env.iter()
            .map(|(key, val)| (*key, val.as_str()))
            .collect::<Vec<_>>(),
        || test(&app, &root, item),
    );
}

#[test]
fn targets_bind_to_a_real_file_and_reject_stale_fingerprints_and_unsafe_paths() {
    with_media(|_, root, item| {
        let (path, id, show) = target(&item).unwrap();
        assert_eq!(show["year"], 2020);
        assert_eq!(identity(&path).unwrap(), id);
        for patch in [
            json!({"relative":"../Demo.mkv"}),
            json!({"relative":"Demo.txt"}),
            json!({"fingerprint":"invalid"}),
            json!({"fingerprint":"1:2"}),
            json!({"fingerprint":"1:2:3:4:5"}),
        ] {
            let mut invalid = item.clone();
            merge(&mut invalid, patch);
            assert!(target(&invalid).is_err());
        }
        for (name, patch, kind, expected) in [
            (
                "anime",
                json!({"kind":"anime","ref":"bangumi:2","episode":"2","season":"3"}),
                "anime",
                "Demo · S3 E2",
            ),
            (
                ".private-video",
                json!({"kind":"av","ref":"av:DEMO-101","title":"DEMO-101"}),
                "av",
                "私密视频",
            ),
            (
                "series",
                json!({"episode":"1","season":"1"}),
                "series",
                "Demo · S1 E1",
            ),
        ] {
            let copy = root.join(name).join("Demo.mkv");
            fs::hard_link(&path, &copy).unwrap();
            let mut other = item.clone();
            merge(&mut other, patch);
            assert_eq!(target(&other).unwrap().2["kind"], kind);
            assert_eq!(label(&other), expected);
        }
        assert!(check_space(&root.join("missing"), 1).is_err());
        assert!(check_space(root, 0).is_err());
        assert!(check_space(root, u64::MAX).is_err());
        let checked = identity(&path).unwrap();
        fs::write(&path, "changed").unwrap();
        assert!(verify_replacement("advance", &json!({}), &path, &checked).is_err());
    });
}

#[test]
fn anime_search_excludes_other_episodes_and_cuts_and_limits_cached_choices() {
    with_media(|app, root, mut item| {
        fs::hard_link(root.join("movie/Demo.mkv"), root.join("anime/Demo.mkv")).unwrap();
        merge(
            &mut item,
            json!({"kind":"anime","ref":"bangumi:123","episode":"2","season":"1"}),
        );
        let mut cache = json!({"expired":{"until":0}});
        for i in 0..1000 {
            cache[format!("old-{i}")] = json!({"until":now()+800});
        }
        *app.choices.lock().unwrap() = cache;
        let mut rss = String::from(
            "<rss><channel><item><title>Demo S01E01</title></item><item><title>Demo S01E02 Upscale</title></item>",
        );
        for i in 1..=151 {
            rss.push_str(&format!("<item><title>Demo S01E02 1080p {i}</title><link>https://example.invalid/{i}</link></item>"));
        }
        rss.push_str("</channel></rss>");
        with_http(
            move |req| match req.url().path() {
                "/rss/anime.xml" => Ok(axum::http::Response::new(rss.clone()).into()),
                _ => Err("offline"),
            },
            || {
                let result =
                    command(app, &mut app.read(), &json!({"op":"search","_movie":item})).unwrap();
                let versions = rows(&result["versions"]);
                assert_eq!(versions.len(), 150);
                assert_eq!(versions[0]["source"], "AniBT");
                assert_eq!(versions[0]["title"], "Demo S01E02 1080p 1");
                let cache = app.choices.lock().unwrap();
                assert_eq!(entries(&cache).count(), 1000);
                assert!(cache.get("expired").is_none());
                for version in versions {
                    assert_eq!(cache[s(&version["choice"])]["movie"], item);
                }
            },
        );
    });
}

fn task(tag: &str, state: &str) -> Value {
    json!({"tags":tag,"hash":"a".repeat(40),"save_path":format!("/stage/{tag}"),"state":state,"dlspeed":500,"progress":if state=="stalledUP"{1.0}else{0.3}})
}

fn job(item: &Value) -> Value {
    json!({"tag":"upgrade-1","hash":"a".repeat(40),"original":target(item).unwrap().1,"ref":item["ref"],"at":now(),"movieId":item["itemId"],"title":label(item)})
}

fn with_provider<T>(list: Value, tasks: Value, test: impl FnOnce() -> T) -> T {
    with_http(
        move |req| match req.url().path() {
            "/service/search" => reply(json!({"torrents":list})),
            "/api/v2/torrents/info" => reply(tasks.clone()),
            "/api/v2/torrents/add" | "/api/v2/torrents/delete" => {
                Ok(axum::http::Response::new("Ok.".to_string()).into())
            }
            other => panic!("unexpected path {other}"),
        },
        test,
    )
}

fn release(size: u64) -> Value {
    json!({"name":"Demo.2020.1080p","infohash":"a".repeat(40),"size_bytes":size,"seeders":4})
}

fn run(app: &Service, st: &mut Value, item: &Value, op: &str, tag: &str) -> Result<Value> {
    command(app, st, &json!({"_movie":item,"op":op,"tag":tag}))
}

#[test]
fn download_is_bound_to_movie_choice_liveness_and_expiration() {
    with_media(|app, _, mut item| {
        let mut st = app.read();
        let mut req = json!({"_movie":item,"op":"download","choice":"missing"});
        assert!(command(app, &mut st, &req).is_err());
        st["live"] = json!(true);
        assert_eq!(
            command(app, &mut st, &req).unwrap_err(),
            "版本选择已失效，请重新搜索"
        );
        app.choices.lock().unwrap()["expired"] = json!({"movie":item,"until":now()-1});
        req["choice"] = json!("expired");
        assert_eq!(
            command(app, &mut st, &req).unwrap_err(),
            "版本选择已失效，请重新搜索"
        );
        with_provider(json!([release(4000)]), json!([]), || {
            let options = run(app, &mut st, &item, "search", "").unwrap();
            assert_eq!(options["versions"][0]["title"], "Demo.2020.1080p");
            req["choice"] = options["versions"][0]["choice"].clone();
            let response = command(app, &mut st, &req).unwrap();
            assert!(
                response["job"]["tag"]
                    .as_str()
                    .unwrap()
                    .starts_with("upgrade-")
            );
            assert_eq!(response["job"]["state"], "等待下载器确认");
            assert!(command(app, &mut st, &req).is_err());
        });
        item["title"] = json!("Other");
        assert!(run(app, &mut st, &item, "cancel", "stale").is_err());
    });
}

#[test]
fn update_requires_verified_tasks_and_reports_progress_or_missing_jobs() {
    with_env(&[("QB_STAGE", "/stage")], || {
        let mut j = json!({"tag":"upgrade-1","hash":"a".repeat(40)});
        assert!(update(&mut j, &[]).unwrap().is_none());
        assert_eq!(j["state"], "等待下载器确认");
        for (state, expected) in [
            ("error", "异常"),
            ("downloading", "下载中"),
            ("stalledUP", "待核验"),
        ] {
            let t = task("upgrade-1", state);
            assert_eq!(update(&mut j, std::slice::from_ref(&t)).unwrap(), Some(t));
            assert_eq!(j["state"], expected);
            assert_eq!(j["speed"], if state == "stalledUP" { 0 } else { 500 });
        }
        j["hash"] = json!("b".repeat(40));
        assert!(update(&mut j, &[task("upgrade-1", "stalledUP")]).is_err());
    });
}

#[test]
fn pending_jobs_can_be_cancelled_and_stale_jobs_cannot_replace_a_changed_target() {
    with_media(|app, _, item| {
        let mut st = app.read();
        st["live"] = json!(true);
        let tag = "upgrade-1";
        st["_upgrades"]["k"] = job(&item);
        with_provider(json!([]), json!([]), || {
            let status = run(app, &mut st, &item, "status", "").unwrap();
            assert_eq!(status["job"]["state"], "等待下载器确认");
            assert_eq!(
                run(app, &mut st, &item, "advance", "").unwrap()["waiting"],
                true
            );
            assert!(num(&st["_quality"]["retry"]["k"]) > now());
            assert_eq!(
                run(app, &mut st, &item, "inspect", tag).unwrap_err(),
                "下载尚未完成"
            );
            for key in ["original", "ref"] {
                st["_upgrades"]["k"][key] = json!("stale");
                assert_eq!(
                    run(app, &mut st, &item, "inspect", tag).unwrap_err(),
                    "原电影已改变，请取消本次升级"
                );
                st["_upgrades"]["k"] = job(&item);
            }
            run(app, &mut st, &item, "cancel", tag).unwrap();
            assert!(st["_upgrades"]["k"].is_null());
        });
        st["_upgrades"]["k"] = job(&item);
        st["_upgrades"]["k"]["at"] = json!(now() - 49 * 3600);
        with_provider(json!([]), json!([task(tag, "downloading")]), || {
            assert_eq!(
                run(app, &mut st, &item, "advance", "").unwrap()["reason"],
                "下载超时，保留原版"
            );
            assert!(st["_upgrades"]["k"].is_null());
        });
    });
}

#[test]
fn manual_replacement_requires_inspection_and_restore_verifies_the_backup() {
    with_media(|app, root, mut item| {
        let mut st = app.read();
        let tag = "upgrade-1";
        let path = root.join("movie/Demo.mkv");
        let original = fs::read(&path).unwrap();
        assert_eq!(
            run(app, &mut st, &item, "status", "").unwrap()["current"]["height"],
            72
        );
        assert!(run(app, &mut st, &item, "restore", tag).is_err());
        let stage = root.join("stage").join(tag);
        fs::create_dir(&stage).unwrap();
        let source = stage.join("Demo.2020.1080p.mkv");
        let wrong = source.with_extension("mp4");
        video(&source, "256x144");
        fs::rename(&source, &wrong).unwrap();
        st["_upgrades"]["k"] = job(&item);
        with_provider(json!([]), json!([task(tag, "stalledUP")]), || {
            assert_eq!(
                run(app, &mut st, &item, "inspect", tag).unwrap_err(),
                "封装格式与原文件不同，请选择同格式版本"
            );
            fs::rename(&wrong, &source).unwrap();
            for op in ["replace", "restore"] {
                assert_eq!(
                    run(app, &mut st, &item, op, tag).unwrap_err(),
                    "请先核验新文件并确认替换"
                );
            }
            assert_eq!(
                run(app, &mut st, &item, "inspect", tag).unwrap()["actual"]["height"],
                144
            );
            assert_eq!(
                run(app, &mut st, &item, "replace", tag).unwrap()["changed"],
                true
            );
        });
        assert_eq!(fs::read(&path).unwrap(), fs::read(&source).unwrap());
        item["fingerprint"] = json!(fingerprint(&path));
        assert_eq!(
            run(app, &mut st, &item, "status", "").unwrap()["restore"],
            tag
        );
        assert!(run(app, &mut st, &item, "restore", "unknown").is_err());
        let revisions = st["_revisions"].clone();
        st["_revisions"]["k"][0]["tag"] = json!("../invalid");
        assert_eq!(
            run(app, &mut st, &item, "restore", "../invalid").unwrap_err(),
            "无效备份"
        );
        st["_revisions"] = revisions.clone();
        st["_revisions"]["k"][0]["original"] = Value::Null;
        assert_eq!(
            run(app, &mut st, &item, "restore", tag).unwrap_err(),
            "备份已变动，无法恢复"
        );
        st["_revisions"] = revisions;
        assert_eq!(
            run(app, &mut st, &item, "restore", tag).unwrap()["changed"],
            true
        );
        assert_eq!(fs::read(path).unwrap(), original);
        assert_eq!(st["_revisions"]["k"], json!([]));
    });
}

#[test]
fn automatic_search_distinguishes_source_failures_missing_upgrades_and_contention() {
    with_media(|app, _, item| {
        let mut st = app.read();
        st["live"] = json!(true);
        let advance = |st: &mut Value| {
            run(app, st, &item, "upgrade", "").unwrap();
            run(app, st, &item, "advance", "").unwrap()
        };
        with_http(
            |_| Err("offline"),
            || assert_eq!(advance(&mut st)["reason"], "资源检查失败"),
        );
        with_provider(json!([]), json!([]), || {
            assert_eq!(advance(&mut st)["reason"], "未找到更优版本")
        });
        with_provider(json!([release(0)]), json!([]), || {
            assert_eq!(advance(&mut st)["reason"], "资源检查失败")
        });
        st["_upgrades"]["other"] = json!({});
        with_provider(json!([release(4000)]), json!([]), || {
            assert_eq!(advance(&mut st), json!({}))
        });
        assert_eq!(st["_quality"]["later"]["k"], true);
    });
}

#[test]
fn automatic_upgrade_submits_and_publishes_a_measured_resolution_increase() {
    with_media(|app, root, item| {
        let mut st = app.read();
        st["live"] = json!(true);
        st["_quality"]["remaining"] = json!(["k"]);
        with_provider(json!([release(4000)]), json!([]), || {
            assert_eq!(
                run(app, &mut st, &item, "advance", "").unwrap()["waiting"],
                true
            );
        });
        let tag = s(&st["_upgrades"]["k"]["tag"]).to_string();
        let stage = root.join("stage").join(&tag);
        fs::create_dir(&stage).unwrap();
        let source = stage.join("Demo.2020.1080p.mkv");
        video(&source, "256x144");
        with_provider(json!([]), json!([task(&tag, "stalledUP")]), || {
            assert_eq!(
                run(app, &mut st, &item, "advance", "").unwrap(),
                json!({"changed":true,"reason":"已升级"})
            );
        });
        assert_eq!(
            fs::read(root.join("movie/Demo.mkv")).unwrap(),
            fs::read(source).unwrap()
        );
        assert_eq!(st["_quality"]["upgraded"], 1);
        assert_eq!(
            st["_quality"]["recent"][0]["version"]["title"],
            "Demo.2020.1080p"
        );
        assert!(st["_upgrades"]["k"].is_null());
    });
}

#[test]
fn private_versions_hide_the_identifier_in_results_and_queued_jobs() {
    with_media(|app, root, mut item| {
        fs::hard_link(
            root.join("movie/Demo.mkv"),
            root.join(".private-video/Demo.mkv"),
        )
        .unwrap();
        merge(
            &mut item,
            json!({"kind":"av","title":"DEMO-101","ref":"av:DEMO-101"}),
        );
        let mut st = app.read();
        st["live"] = json!(true);
        with_env(&[("AV_SOURCE", "torrents-csv")], || {
            with_provider(
                json!([{"name":"DEMO-101","infohash":"a".repeat(40)}]),
                json!([]),
                || {
                    let result = run(app, &mut st, &item, "search", "").unwrap();
                    assert!(s(&result["versions"][0]["title"]).starts_with("私密视频 "));
                    assert!(!result.to_string().contains("DEMO-101"));
                    let job=command(app,&mut st,&json!({"op":"download","_movie":item,"choice":result["versions"][0]["choice"]})).unwrap();
                    assert!(!job.to_string().contains("DEMO-101"));
                },
            )
        });
    });
}
