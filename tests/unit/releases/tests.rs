use super::{
    anime_score, height, indexed, label, number, private_index, private_pages, prowlarr, rank,
    search, sensitive, tokyo,
};
use crate::support::{reply, with_env, with_http};
use serde_json::{Value, json};
use std::fs;

fn movie() -> Value {
    json!({"title":"Ocean","kind":"movie","ref":"tmdb:42","year":2024})
}
fn private() -> Value {
    json!({"title":"DEMO-123","kind":"av"})
}
fn magnet(c: &str) -> String {
    format!("magnet:?xt=urn:btih:{}", c.repeat(40))
}

#[cfg_attr(test, test)]
pub fn requires_one_complete_identified_episode_or_movie() {
    assert_eq!(number(&private(), "DEMO-123 HEVC1080"), Some(1));
    let film = movie();
    assert_eq!(height("4K"), 2160);
    assert_eq!(rank("720p CHS HEVC"), 72011);
    for bad in [
        "Ocean 2024 2020",
        "Ocean 2024 sample",
        "Oceans 2024",
        "Ocean 2024\n",
        "Ocean 2024 S01E01",
        "Ocean 2024 TMDB:41",
        "Ocean",
        &"a".repeat(2049),
    ] {
        assert_eq!(number(&film, bad), None, "{bad}");
    }
    for title in ["Ocean TMDB:42", "Ocean 2024 2160", "Ocean 2024 2024"] {
        assert_eq!(number(&film, title), Some(1), "{title}");
    }
    let mut series =
        json!({"title":"Sky","kind":"series","ref":"tvmaze:15","year":2024,"season":2,"total":2});
    for bad in [
        "Sky S01E02",
        "Sky S02E00",
        "Sky S02E03",
        "Sky S02E01 S02E02",
        "Sky S02E01-02",
        "Sky 2024 Remake S02E01",
        "Sky 1998 S02E01",
    ] {
        assert_eq!(number(&series, bad), None, "{bad}");
    }
    assert_eq!(number(&series, "Sky 2024 S02E01"), Some(1));
    series["total"] = json!(0);
    series["year"] = json!(0);
    assert_eq!(number(&series, "Sky 第2季第3集"), Some(3));
    for bad in ["DEMO-123 DEMO-124", "DEMO-123-A", "DEMO-123.002", "unknown"] {
        assert_eq!(number(&private(), bad), None, "{bad}");
    }
    assert_eq!(number(&private(), "demo_123"), Some(1));
}

fn release(title: &str) -> Value {
    json!({"n":2,"title":title,"url":magnet("a"),"size":1048577})
}
#[cfg_attr(test, test)]
pub fn filters_ranges_specials_links_and_automatic_resolution() {
    let auto = json!({"automatic":true});
    for (show, row, message) in [
        (json!({}), release("OVA"), "待确认集数或特别篇"),
        (json!({"start":3}), release("show"), "超出范围或已忽略"),
        (json!({"end":1}), release("show"), "超出范围或已忽略"),
        (json!({}), json!({"n":5001}), "超出范围或已忽略"),
        (auto.clone(), release("720p 1080p"), "等待高清单集"),
        (auto.clone(), release("no resolution"), "等待高清单集"),
        (auto, release("batch 1080p"), "排除合集"),
        (
            json!({}),
            json!({"url":"https://test.example/x"}),
            "缺少种子链接",
        ),
        (
            json!({}),
            json!({"url":"http://test.example/x.torrent"}),
            "缺少种子链接",
        ),
        (json!({"limit":1}), release("show"), "超过大小限制"),
        (
            json!({"include":["1080p"]}),
            release("720p"),
            "缺少必需条件",
        ),
        (
            json!({"exclude":["1080p"]}),
            release("1080p"),
            "命中排除条件",
        ),
    ] {
        assert_eq!(anime_score(&show, &row), Err(message));
    }
}

#[cfg_attr(test, test)]
pub fn applies_group_version_soft_preferences_and_subtitle_weights() {
    let show = json!({"total":12,"limit":2,"groups":["other","group"],"include":["{{quality}}:1080p","CHS|CHT","{{soft}}:BDRip"],"exclude":["CAM"],"prefer":["unused","BDRip"]});
    let mut row = release("[group] 1080p BDRip CHS v3");
    row["url"] = json!("https://example.test/a.torrent");
    assert_eq!(anime_score(&show, &row), Ok(1_080_113_993));
    row["group"] = json!("Other");
    assert_eq!(anime_score(&show, &row), Ok(1_080_114_993));
    for (name, subtitle, weight) in [
        ("简中", "", 3),
        ("繁中", "", 2),
        ("内封", "", 1),
        ("test", "EN", 1),
        ("test", "", 0),
        ("RAW", "", 0),
        ("简中", "NONE", 0),
    ] {
        let mut item = release(&format!("1080p {name}"));
        item["subtitle"] = json!(subtitle);
        assert_eq!(
            anime_score(&json!({"automatic":true}), &item),
            Ok(1_080_010_001 + (2 * weight + 1) * 10_000_000_000),
            "{name}"
        );
    }
}

fn with_index(test: impl FnOnce()) {
    with_env(
        &[
            ("PROWLARR_URL", "https://index.test"),
            ("PROWLARR_API_KEY", "testkey"),
        ],
        test,
    )
}
fn indexers() -> Value {
    json!([
        {"id":0,"enable":true,"privacy":"public","protocol":"torrent"},
        {"id":1,"enable":true,"privacy":"public","protocol":"torrent"},
        {"id":2,"enable":true,"privacy":"private","protocol":"torrent"},
        {"id":3,"enable":true,"privacy":"public","protocol":"usenet"},
        {"id":4,"enable":false,"privacy":"public","protocol":"torrent"}
    ])
}
#[cfg_attr(test, test)]
pub fn protects_api_keys_and_rejects_untrusted_indexer_settings() {
    assert_eq!(label(), "Torrents.csv");
    assert!(prowlarr("Show", "movie").is_err());
    assert!(sensitive("line\n"));
    assert_eq!(indexed("  ", "movie"), Err("无效检索词"));
    assert_eq!(indexed("token=abc", "movie"), Err("无效检索词"));
    assert_eq!(
        indexed("Ocean", "movie"),
        Err("Torrents.csv 无法连接索引服务")
    );
    with_http(
        |_| reply(json!({})),
        || assert_eq!(indexed("Ocean", "movie"), Err("无效的索引响应")),
    );
    with_env(&[("PROWLARR_API_KEY", "testkey")], || {
        assert!(sensitive("hello testkey"));
        assert_eq!(label(), "Prowlarr");
        for addr in [
            "invalid",
            "ftp://host",
            "https://user@host",
            "https://:pass@host",
            "https://host?q",
            "https://host#test",
        ] {
            with_env(&[("PROWLARR_URL", addr)], || {
                assert_eq!(
                    prowlarr("show", "movie"),
                    Err("请检查 Prowlarr 地址与 API Key"),
                    "{addr}"
                )
            });
        }
    });
    with_index(|| {
        assert_eq!(indexed("Ocean", "movie"), Err("Prowlarr 无法连接索引服务"));
        with_http(
            |_| reply(json!([])),
            || {
                assert_eq!(
                    prowlarr("Ocean", "movie"),
                    Err("请在 Prowlarr 启用公开 BT 索引站")
                )
            },
        );
        with_http(
            |req| {
                if req.url().path().ends_with("/indexer") {
                    reply(indexers())
                } else {
                    Err("offline")
                }
            },
            || assert_eq!(prowlarr("Ocean", "movie"), Err("Prowlarr 无法连接索引服务")),
        );
    })
}

#[cfg_attr(test, test)]
pub fn sends_public_indexer_ids_and_filters_category_and_protocol() {
    with_index(|| {
        with_http(
            |r| {
                assert_eq!(r.headers()["X-Api-Key"], "testkey");
                if r.url().path() == "/api/v1/indexer" {
                    return reply(indexers());
                }
                let q = r.url().query().unwrap();
                assert!(q.contains("indexerIds=1"));
                assert_eq!(q.matches("indexerIds=").count(), 1);
                reply(json!([
                    {"protocol":"usenet","indexerId":1},
                    {"protocol":"torrent","indexerId":4},
                    {"protocol":"torrent","indexerId":1,"categories":[{"id":2010},{"id":105000}],"name":"movie"},
                    {"protocol":"torrent","indexerId":1,"categories":[{"id":5010}],"name":"series"}
                ]))
            },
            || {
                for kind in ["movie", "series"] {
                    let result = indexed("Ocean", kind).unwrap();
                    assert_eq!(result.len(), 1);
                    assert_eq!(result[0]["name"], kind);
                }
            },
        )
    });
}

#[cfg_attr(test, test)]
pub fn retains_only_safe_unique_public_magnets_and_matching_provider_ids() {
    let title = "Ocean 2024";
    with_http(
        move |_| {
            reply(json!({"torrents":[
                {"name":"Ocean 2020"},
                {"name":title,"private":true},
                {"name":title,"privacy":"private"},
                {"name":title,"protocol":"usenet"},
                {"name":"Ocean 2024 token=123"},
                {"name":title},
                {"name":title,"infohash":"a".repeat(40),"tmdbId":8},
                {"name":title,"hash":"b".repeat(40),"tmdbId":42,"tvMazeId":2,"size":123,"seeders":4,"privacy":"public","protocol":"torrent"},
                {"name":title,"infoHash":"b".repeat(40)},
                {"title":title,"magnetUrl":magnet("c"),"size_bytes":7}
            ]}))
        },
        || {
            let mut show = movie();
            show["originalTitle"] = json!("oCean");
            let found = search(crate::Sources::default(), "javdb-javbus", &mut show).unwrap();
            assert_eq!(found,json!([{"title":title,"url":magnet("b"),"score":0,"size":123,"seeders":4},{"title":title,"url":magnet("c"),"score":0,"size":7}]).as_array().unwrap().clone());
        },
    );
    with_env(&[("MYMEDIA_TEST_GATEWAY", "1")], || {
        assert_eq!(
            search(crate::Sources::default(), "javdb-javbus", &mut movie())
                .unwrap()
                .len(),
            2
        )
    });
}

#[cfg_attr(test, test)]
pub fn retries_with_verified_wikidata_english_alias_only_when_empty() {
    with_http(
        |r| match r.url().host_str().unwrap() {
            "www.wikidata.org" => reply(
                json!({"entities":{"Q42":{"id":"Q42","labels":{"zh":{"value":"海洋"},"en":{"value":"Ocean"}},"claims":{
                    "P31":[{"mainsnak":{"datavalue":{"value":{"id":"Q11424"}}}}],
                    "P577":[{"mainsnak":{"datavalue":{"value":{"precision":11,"time":"+2024-01-01T00:00:00Z"}}}}]
                }}}}),
            ),
            "torrents-csv.com" if r.url().query().unwrap().contains("q=Ocean") => {
                reply(json!({"torrents":[{"name":"Ocean 2024","hash":"a".repeat(40)}]}))
            }
            "torrents-csv.com" => reply(json!({"torrents":[]})),
            _ => panic!("unexpected {r:?}"),
        },
        || {
            let mut row = json!({"kind":"movie","title":"海洋","year":2024,"ref":"wikidata:Q42"});
            assert_eq!(
                search(crate::Sources::default(), "javdb-javbus", &mut row)
                    .unwrap()
                    .len(),
                1
            );
            assert_eq!(row["_english"], "Ocean");
            let mut other = movie();
            other["title"] = json!("Other");
            assert_eq!(
                search(crate::Sources::default(), "javdb-javbus", &mut other),
                Ok(vec![])
            );
        },
    );
}

fn rss(links: &str) -> String {
    format!(
        r#"<rss><channel><item><category>Other</category></item><item><title>DEMO-123</title><category>JAV</category><description><![CDATA[{links}]]></description></item></channel></rss>"#
    )
}

#[cfg_attr(test, test)]
pub fn feed_requires_one_valid_magnet_and_consistent_display_name() {
    let link = format!(r#"<a href="{}&dn=DEMO-123">show</a>"#, magnet("a"));
    assert_eq!(tokyo("bad", &private()), Err("订阅源无效"));
    assert_eq!(tokyo("<rss/>", &private()), Err("订阅源无效"));
    for content in [
        "",
        "<a href='magnet:?bad'>bad</a>",
        &link.repeat(2),
        &link.replace("123", "124"),
    ] {
        assert_eq!(tokyo(&rss(content), &private()), Ok(vec![]), "{content}");
    }
    assert_eq!(
        tokyo(&rss(&link), &private()).unwrap(),
        [json!({"name":"DEMO-123","infohash":"a".repeat(40)})]
    );
}

#[cfg_attr(test, test)]
pub fn private_detail_requires_matching_link_page_and_release_codes() {
    assert!(private_pages("DEMO-123").is_empty());
    with_http(
        |r| {
            let content=match r.url().path(){
            "/search"=>r#"<a href="/v/bad!">DEMO-123</a><a href="/v/other">DEMO-124</a><a href="/v/other_header">DEMO-123</a><a href="/v/no_match">DEMO-123</a><a href="/v/good">DEMO-123</a>"#.to_owned(),
            "/v/other_header"=>"<h2>DEMO-456</h2>".into(),
            "/v/no_match"=>format!(r#"<h3>DEMO-123</h3><a href="magnet:?bad">DEMO-123</a><a href="{}">DEMO-456</a>"#,magnet("a")),
            "/v/good"=>format!(r#"<h2>DEMO-123</h2><a href="{}">DEMO-123</a>"#,magnet("b")),
            _=>panic!("unexpected {r:?}"),
        };
            Ok(axum::http::Response::new(content).into())
        },
        || {
            let mut show = private();
            assert_eq!(
                search(crate::Sources::default(), "javdb-javbus", &mut show).unwrap()[0]["url"],
                magnet("b")
            );
            show["_exclude"] = json!(["b".repeat(40)]);
            assert_eq!(
                search(crate::Sources::default(), "javdb-javbus", &mut show),
                Ok(vec![])
            );
            with_env(&[("AV_SOURCE", "multi")], || {
                assert_eq!(
                    search(crate::Sources::default(), "multi", &mut private())
                        .unwrap()
                        .len(),
                    1
                )
            });
        },
    );
}

fn with_private_root(test: impl FnOnce()) {
    let tmp = tempfile::tempdir().unwrap();
    let folder = tmp.path().canonicalize().unwrap().join(".private-video");
    fs::create_dir(&folder).unwrap();
    fs::write(folder.join(".media-subscriptions-root"), []).unwrap();
    with_env(
        &[
            ("AV_LIBRARY", folder.to_str().unwrap()),
            ("AV_SOURCE", "multi"),
        ],
        test,
    );
}
#[cfg_attr(test, test)]
pub fn private_source_modes_check_mount_and_reject_invalid_results() {
    with_env(&[("AV_SOURCE", "unknown")], || {
        assert_eq!(
            search(crate::Sources::default(), "unknown", &mut private()),
            Err("私密订阅来源配置无效，请检查 AV_SOURCE")
        )
    });
    assert!(private_index(&private(), "multi").is_err());
    with_private_root(|| {
        assert_eq!(
            private_index(&private(), "multi"),
            Err("私密索引暂时不可用")
        );
        with_http(
            |r| {
                assert_eq!(r.url().host_str(), Some("torrents-csv.com"));
                reply(
                    json!({"torrents":[{"name":"DEMO-124","hash":"a".repeat(40)},{"name":"DEMO-123","hash":"b".repeat(40)}]}),
                )
            },
            || {
                let rows =
                    search(crate::Sources::default(), "torrents-csv", &mut private()).unwrap();
                assert_eq!(rows.len(), 1);
                assert_eq!(rows[0]["url"], magnet("b"));
            },
        );
    });
}

#[cfg_attr(test, test)]
pub fn private_sources_retry_cold_results_and_skip_excluded_or_unsafe_rows() {
    with_private_root(|| {
        with_http(
            |r| match r.url().host_str().unwrap() {
                "javdb.com" | "www.javbus.com" => Err("offline"),
                "torrents-csv.com" => reply(json!({"torrents":[
                    {"name":"DEMO-123","private":true},
                    {"name":"DEMO-123","privacy":"private"},
                    {"name":"DEMO-123","protocol":"usenet"},
                    {"name":"DEMO-123 token=foo"},
                    {"name":"DEMO-456"},
                    {"name":"DEMO-123"},
                    {"name":"DEMO-123","hash":"e".repeat(40)},
                    {"name":"DEMO-123","hash":"a".repeat(40),"privacy":"public","protocol":"torrent","seeders":0}
                ]})),
                "apibay.org" => reply(json!([
                    {"status":"banned"},{"category":"200"},
                    {"name":"DEMO-123","category":"501","info_hash":"b".repeat(40),"seeders":"0"}
                ])),
                "api.knaben.org" => reply(json!({"hits":[
                    {"category":"other"},{"category":"XXX","unsafe":true},
                    {"category":"XXX","banned":true},
                    {"category":"XXX","unsafe":false,"name":"DEMO-123","hash":"c".repeat(40),"seeders":10,"liveSeeders":0}
                ]})),
                "www.tokyotosho.info" => Ok(axum::http::Response::new(rss(&format!(
                    r#"<a href="{}">DEMO-123</a>"#,
                    magnet("d")
                )))
                .into()),
                _ => panic!("unexpected {r:?}"),
            },
            || {
                let mut row = private();
                row["_exclude"] = json!(["e".repeat(40)]);
                let rows = search(crate::Sources::default(), "multi", &mut row).unwrap();
                assert_eq!(rows.len(), 4);
                for (item, id) in rows.iter().zip(["a", "b", "c", "d"]) {
                    assert_eq!(item["url"], magnet(id));
                    assert_eq!(item["title"], "DEMO-123");
                }
                assert_eq!(rows[2]["seeders"], 0);
            },
        )
    });
}

#[cfg_attr(test, test)]
pub fn treats_special_markers_as_part_of_an_identified_movie_only() {
    let mut film = movie();
    let mut series = film.clone();
    series["kind"] = json!("series");
    assert_eq!(number(&series, "Ocean S01E01 特别篇"), None);
    assert_eq!(number(&film, "Ocean 2024 Bonus"), None);
    assert_eq!(number(&film, "Ocean 2024 特别篇"), None);
    film["title"] = json!("Ocean 第三季 特别篇 BONUS STAGE");
    let title = "Ocean 第三季 特别篇 BONUS STAGE (2024) [tmdbid=42]";
    assert_eq!(number(&film, title), Some(1));
    for suffix in [" Bonus", " 特别篇", " E01", " OVA 02", " sample", " S00E07"] {
        assert_eq!(number(&film, &format!("{title}{suffix}")), None, "{suffix}");
    }
    assert_eq!(number(&film, "Ocean 第三季 特别篇 BONUS STAGE 2023"), None);
    assert_eq!(number(&film, "Ocean 第三季 特别篇 BONUS STAGE"), None);
}
