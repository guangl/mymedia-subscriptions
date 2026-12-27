use super::{aliases, check_space, check_submission, links, manifest, search, select};
use crate::support::{reply, with_env, with_http};
use crate::{downloads::torrent_hash, model::busy, recovery, rows, s};
use serde_json::{Value, json};
use std::fs::{self, File};

pub(crate) fn show() -> Value {
    json!({"kind":"series","ref":"tvmaze:42","title":"12.3","year":2018,"season":2,"total":2})
}

pub(super) fn data(names: &[&str]) -> Vec<u8> {
    let files = names
        .iter()
        .map(|x| format!("d6:lengthi1048576e4:pathl{}:{x}ee", x.len()))
        .collect::<String>();
    format!("d4:infod5:filesl{files}e4:name6:Season12:piece lengthi8388608e6:pieces20:12345678901234567890ee").into_bytes()
}

fn parse(names: &[&str]) -> Option<Value> {
    let b = data(names);
    manifest::parse(&b, &torrent_hash(&b)?, &show(), &["12.3: Some Name".into()])
}

#[test]
fn requires_verified_alias_and_independent_magnet() {
    let mut doc = json!({"id":42,"name":"12.3","language":"Japanese","premiered":"2018-01-01","_embedded":{"akas":[{"name":"12.3-架空の話","country":{"code":"JP"}},{"name":"12.3: Some Name"},{"name":"12.3 Season II"}]}});
    assert_eq!(
        aliases(&show(), &doc, 42),
        ["12.3-架空の話", "12.3: Some Name"]
    );
    doc["id"] = json!(41);
    assert!(aliases(&show(), &doc, 42).is_empty());
    let hash = "1234567890abcdef1234567890abcdef12345678";
    let html = format!(r#"href="/torrent/2025/02/02/{hash}.torrent""#);
    let mut garden = json!({"resources":[{"type":"日剧","title":"【合集】","magnet":format!("magnet:?xt=urn:btih:{hash}")}]});
    assert_eq!(links(&garden, &html).len(), 1);
    assert!(links(&garden, &html.replace(hash, &"a".repeat(40))).is_empty());
    garden["resources"][0]["title"] = json!("特别篇合集");
    assert!(links(&garden, &html).is_empty());
}

#[test]
fn rejects_mixed_seasons_duplicates_samples_and_unpaired_subtitles() {
    let one = "12.3.Some.Name.S02EP01.mkv";
    let two = "12.3.Some.Name.S02EP02.mkv";
    assert!(parse(&[one, two]).is_some());
    for bad in [
        "12.3.Some.Name.S01EP02.mkv",
        "12.3.Some.Name.S02EP01.mp4",
        "12.3.Some.Name.S02EP02.sample.mkv",
        "12.3.Other.S02EP02.mkv",
        "../12.3.Some.Name.S02EP02.mkv",
    ] {
        assert!(parse(&[one, bad]).is_none(), "{bad}");
    }
    for bad in ["SP.mkv", "other.srt", "post.exe", "../bad.srt"] {
        assert!(parse(&[one, two, bad]).is_none())
    }
    assert!(manifest::parse(&data(&[one, two]), &"a".repeat(40), &show(), &[]).is_none());
}

#[test]
fn reserves_once_and_delivers_only_the_matching_subtitles() {
    let names = [
        "12.3.Some.Name.S02EP01.mkv",
        "12.3.Some.Name.S02EP02.mkv",
        "12.3.Some.Name.S02EP01.Cht.srt",
        "12.3.Some.Name.S02EP02.Eng.srt",
    ];
    let pack = parse(&names).unwrap();
    let job = json!({"_pack":pack,"n":1,"_episodes":[1,2],"hash":pack["digest"],"key":"show","state":"downloading"});
    let state = json!({"jobs":{"parent":job}});
    assert_eq!(busy(&state, "show"), [1, 2]);
    assert!(recovery::capacity(&state));
    let temp = tempfile::tempdir().unwrap();
    let folder = temp.path().join(s(&pack["root"]));
    fs::create_dir(&folder).unwrap();
    let paths = names
        .iter()
        .map(|name| {
            let path = folder.join(name);
            File::create(&path).unwrap().set_len(1048576).unwrap();
            path
        })
        .collect::<Vec<_>>();
    let mut selected = paths.clone();
    select(&show(), &job, temp.path(), &mut selected).unwrap();
    assert_eq!(selected, [paths[0].clone(), paths[2].clone()]);
    File::create(&paths[3]).unwrap();
    assert!(select(&show(), &job, temp.path(), &mut paths.clone()).is_err());
    assert_eq!(rows(&job["_episodes"]).len(), 2);
}

pub(crate) fn doc() -> Value {
    json!({"id":42,"name":"12.3","language":"Japanese","premiered":"2018-01-01","_embedded":{"akas":[{"name":"架空の話","country":{"code":"JP"}},{"name":"12.3: Some Name"},{"name":"Other","country":{"code":"US"}},{"name":"z".repeat(121)}]}})
}
pub(crate) fn sample() -> Vec<u8> {
    data(&["12.3.Some.Name.S02EP01.mkv", "12.3.Some.Name.S02EP02.mp4"])
}

#[test]
fn searches_only_for_verified_japanese_shows() {
    let mut row = show();
    assert_eq!(aliases(&row, &doc(), 42), ["架空の話", "12.3: Some Name"]);
    for (k, v) in [
        ("language", "English"),
        ("premiered", "2019-01-01"),
        ("name", "Other"),
    ] {
        let mut bad = doc();
        bad[k] = json!(v);
        assert!(aliases(&row, &bad, 42).is_empty());
    }
    row["year"] = Value::Null;
    assert!(aliases(&row, &doc(), 42).is_empty());
    assert_eq!(search(&json!({"ref":"tmdb:42"})), Ok(None));
    with_env(&[("MYMEDIA_METADATA_URL", "https://example.test")], || {
        assert_eq!(search(&show()), Ok(None))
    });
    with_http(
        |_| reply(json!({})),
        || assert_eq!(search(&show()), Ok(None)),
    );
}

#[test]
fn checks_two_index_sources_before_accepting_the_manifest() {
    for outcome in ["missing", "invalid", "valid"] {
        let bytes = sample();
        let h = torrent_hash(&bytes).unwrap();
        let hash = h.clone();
        with_http(
            move |r| match r.url().host_str().unwrap() {
                "api.tvmaze.com" => reply(doc()),
                "api.animes.garden" => reply(json!({"resources":[
                    {"type":"电影","title":"合集"},
                    {"type":"日剧","title":"单集"},
                    {"type":"日剧","title":"全集","magnet":format!("magnet:?xt=urn:btih:{h}")}
                ]})),
                "share.xfsub.org" if r.url().path() == "/search.php" => Ok(
                    axum::http::Response::new(format!(r#"href="/torrent/2025/02/02/{h}.torrent""#))
                        .into(),
                ),
                "share.xfsub.org" => match outcome {
                    "missing" => Err("unavailable"),
                    "invalid" => reply(json!({})),
                    _ => Ok(axum::http::Response::new(bytes.clone()).into()),
                },
                _ => panic!("unexpected {r:?}"),
            },
            || match outcome {
                "missing" => assert_eq!(search(&show()), Err("整季种子暂时无法获取")),
                "invalid" => assert_eq!(search(&show()), Ok(None)),
                _ => {
                    let row = search(&show()).unwrap().unwrap();
                    assert_eq!(row["_episodes"], json!([1, 2]));
                    assert_eq!(row["size"], 2097152);
                    assert_eq!(row["_pack"]["digest"], hash);
                }
            },
        );
    }
}

#[test]
fn checks_digest_and_both_download_and_library_space() {
    let row = json!({"_pack":{"digest":"abcd"},"size":123});
    assert_eq!(check_submission(&json!({}), ""), Ok(()));
    assert!(check_submission(&row, "wrong").is_err());
    let tmp = tempfile::tempdir().unwrap();
    let root = tmp.path().canonicalize().unwrap();
    let series = root.join("series");
    let stage = root.join("stage");
    assert_eq!(check_space(&stage, 123), Err("无法核对整季下载空间"));
    for dir in [&stage, &series] {
        fs::create_dir(dir).unwrap();
        File::create(dir.join(".media-subscriptions-root")).unwrap();
    }
    with_env(
        &[
            ("STAGE", stage.to_str().unwrap()),
            ("SERIES_LIBRARY", series.to_str().unwrap()),
            ("MIN_GIB", "0"),
        ],
        || {
            assert_eq!(check_submission(&row, "abcd"), Ok(()));
            assert_eq!(
                check_submission(&json!({"_pack":{"digest":"abcd"},"size":u64::MAX}), "abcd"),
                Err("整季下载及入库空间不足")
            );
            assert_eq!(check_space(&stage, u64::MAX), Err("整季下载及入库空间不足"));
        },
    );
}

#[test]
fn rejects_changed_parent_missing_files_and_incomplete_or_duplicate_episodes() {
    let names = ["12.3.Some.Name.S02EP01.mkv", "12.3.Some.Name.S02EP02.mkv"];
    let pack = parse(&names).unwrap();
    let job = json!({"_pack":pack,"n":1,"_episodes":[1,2],"hash":pack["digest"]});
    let tmp = tempfile::tempdir().unwrap();
    let dir = tmp.path().join("Season");
    fs::create_dir(&dir).unwrap();
    let one = dir.join(names[0]);
    let two = dir.join(names[1]);
    let rejects = |row: &Value, mut paths: Vec<_>| {
        assert_eq!(
            select(&show(), row, tmp.path(), &mut paths),
            Err(manifest::INVALID)
        )
    };
    rejects(&job, vec![]);
    rejects(&job, vec![tmp.path().join(names[0]), two.clone()]);
    rejects(&job, vec![one.clone(), two.clone()]);
    File::create(&one).unwrap().set_len(1048576).unwrap();
    rejects(&job, vec![one.clone(), one.clone()]);
    let mut incomplete = job;
    incomplete["_pack"]["sizes"]
        .as_object_mut()
        .unwrap()
        .remove(names[1]);
    rejects(&incomplete, vec![one]);
}
