use super::{
    aliases, anime_score, height, indexed, number, private_index, private_pages, rank, search,
    season_pack, sensitive, tokyo,
};
use crate::{
    feeds::{feed_report, mikan},
    model::{build, feed, single_special, validate},
    season_packs::manifest::tests::two_episodes,
    support::{reply, with_env, with_http},
    torrent::torrent_hash,
};
use axum::http::Response;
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

fn special() -> Value {
    build(
        &json!({"kind":"anime","title":"Demo","automatic":true,"bgm":42,"season":0,
            "start":35,"end":35,"total":1,"feeds":[{"url":feed(42)}],"exclude":[]}),
        true,
        false,
    )
    .unwrap()
}

#[cfg_attr(test, test)]
pub fn season_zero_requires_one_explicit_special_and_its_own_subject_feed() {
    let show = special();
    assert!(single_special(&show));
    assert_eq!(show["feeds"][0]["offset"], 0);
    for change in [
        json!({"kind":"series","ref":"tmdb:42"}),
        json!({"season":null}),
        json!({"total":2}),
        json!({"start":0,"end":0}),
        json!({"start":5001,"end":5001}),
        json!({"end":36}),
        json!({"bgm":0,"feeds":[{"url":feed(0),"offset":0}]}),
        json!({"feeds":[]}),
        json!({"feeds":[{"url":feed(1),"offset":0}]}),
        json!({"feeds":[{"url":feed(42),"offset":1}]}),
        json!({"feeds":[{"url":feed(42),"offset":0},{"url":feed(42),"offset":0}]}),
        json!({"corrections":{"Demo":35}}),
        json!({"renew":true}),
        json!({"upgrade":true}),
    ] {
        let mut invalid = show.clone();
        crate::merge(&mut invalid, change);
        assert!(!single_special(&invalid), "{invalid}");
        assert!(validate(&invalid).is_err(), "{invalid}");
    }
}

#[cfg_attr(test, test)]
pub fn special_keeps_subject_number_and_never_searches_the_main_series() {
    with_http(
        |req| {
            assert_eq!(req.url().as_str(), feed(42));
            Ok(Response::new(
                "<rss><channel>
                 <item><title>Demo SP 1080p</title><type>anime</type><bgmId>42</bgmId><episode>1</episode></item>
                 <item><title>Demo 1080p</title><bgmId>43</bgmId><episode>1</episode></item>
                 <item><title>Demo S01E01</title><episode>1</episode></item>
                 </channel></rss>",
            ).into())
        },
        || {
            let report = feed_report(None, &special());
            assert!(report.errors.is_empty() && report.warnings.is_empty());
            assert_eq!(report.items.len(), 1);
            assert_eq!(report.items[0]["ep"], 1);
            assert_eq!(report.items[0]["title"], "Demo SP 1080p");
        },
    );
}

#[cfg_attr(test, test)]
pub fn special_markers_do_not_bypass_other_episode_filters() {
    let show = special();
    let mut regular = show.clone();
    regular["season"] = json!(1);
    for marker in ["SP", "OVA", "OAD"] {
        let mut row = release(&format!("Demo [{marker}] 1080p"));
        row["n"] = json!(35);
        assert!(anime_score(&show, &row).is_ok());
        assert_eq!(anime_score(&regular, &row), Err("待确认集数或特别篇"));
        row["episodeRange"] = json!("1-2");
        assert!(anime_score(&show, &row).is_err());
    }
    for name in [
        "SP NCOP 1080p",
        "NCED 1080p",
        "剧场版 1080p",
        "总集篇 1080p",
        "SP 720p",
        "SP 合集 1080p",
        "SP 1.5 1080p",
    ] {
        let mut row = release(name);
        row["n"] = json!(35);
        assert!(anime_score(&show, &row).is_err(), "{name}");
    }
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

#[cfg_attr(test, test)]
pub fn rejects_sensitive_search_terms_and_malformed_index_responses() {
    for (status, message) in [
        (500, "Torrents.csv HTTP 500"),
        (418, "Torrents.csv HTTP 请求失败"),
    ] {
        with_http(
            move |_| Ok(Response::builder().status(status).body("").unwrap().into()),
            || assert_eq!(indexed("Ocean"), Err(message)),
        );
    }
    with_http(
        |req| {
            let query = req.url().query_pairs().next().unwrap().1;
            match query.as_ref() {
                "Re Monster" => Ok(Response::builder().status(500).body("").unwrap().into()),
                "怪物转生" => reply(
                    json!({"torrents":[{"name":"Re.Monster S01E01","infohash":"a".repeat(40)}]}),
                ),
                other => panic!("{other}"),
            }
        },
        || {
            let mut show = json!({"kind":"series","title":"怪物转生","season":1,"originalTitle":"Ｒｅ：Monster!"});
            assert_eq!(
                search(crate::Sources::default(), "", &mut show)
                    .unwrap()
                    .len(),
                1
            );
            show["title"] = json!("Re:Monster");
            assert_eq!(
                search(crate::Sources::default(), "", &mut show),
                Err("Torrents.csv HTTP 500")
            );
            show["originalTitle"] = json!("token=secret");
            show["title"] = json!("!?!");
            assert_eq!(
                search(crate::Sources::default(), "", &mut show),
                Err("无效检索词")
            );
        },
    );
    assert!(sensitive("line\n"));
    for query in [
        "  ",
        "token=abc",
        "magnet:?xt=anything",
        "https://other.test",
    ] {
        assert_eq!(indexed(query), Err("无效检索词"));
    }
    assert_eq!(indexed("Ocean"), Err("Torrents.csv 无法连接索引服务"));
    with_http(
        |_| reply(json!({})),
        || assert_eq!(indexed("Ocean"), Err("Torrents.csv 响应格式无效")),
    );
}

#[cfg_attr(test, test)]
pub fn movies_and_series_use_the_same_public_torrents_index() {
    with_http(
        |request| {
            assert_eq!(
                request.url().as_str(),
                "https://torrents-csv.com/service/search?q=Ocean&size=100"
            );
            assert!(!request.headers().contains_key("authorization"));
            assert!(!request.headers().contains_key("x-api-key"));
            reply(json!({"torrents":[
                {"name":"Ocean 2024","infohash":"a".repeat(40)},
                {"name":"Ocean S01E02","infohash":"b".repeat(40)}
            ]}))
        },
        || {
            for (mut show, hash) in [
                (movie(), "a"),
                (json!({"title":"Ocean","kind":"series","season":1}), "b"),
            ] {
                let result = search(crate::Sources::default(), "", &mut show).unwrap();
                assert_eq!(result.len(), 1);
                assert_eq!(result[0]["url"], magnet(hash));
            }
        },
    );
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
                {"name":title,"infohash":"b".repeat(40),"tmdbId":42,"tvMazeId":2,"size_bytes":123,"seeders":4,"privacy":"public","protocol":"torrent"},
                {"name":title,"infohash":"b".repeat(40)},
                {"name":title,"infohash":"c".repeat(40),"size_bytes":7}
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

#[cfg_attr(test, test)]
pub fn quality_aliases_are_bound_to_the_correct_subject_and_season() {
    let show = json!({"kind":"series","title":"不死者之王","_english":"Overlord","season":4,"_qualityBgm":335389,"_qualityEpisode":13});
    let mut doc = json!({"id":335389,"type":2,"infobox":[{"key":"别名","value":[{"v":"Overlord"},{"v":"Oobaaroodo"},{"v":"https://example.invalid"}]}]});
    assert_eq!(aliases(&show, &doc), vec!["Overlord", "Oobaaroodo"]);
    let mut season = show.clone();
    season["qualityTitle"] = json!("OVERLORD 第四季");
    assert!(aliases(&season, &Value::Null).contains(&"OVERLORD".to_string()));
    doc["id"] = json!(77);
    assert!(aliases(&show, &doc).is_empty());
    for good in [
        "Overlord S04 [1080p]",
        "[Group][不死者之王 第四季][01-13TV全集+SP][1080P]",
        "不死者之王 第四季",
    ] {
        assert!(season_pack(&show, good), "{good}");
    }
    for bad in [
        "Other S04",
        "Overlord S04E01",
        "Overlord S03",
        "Overlord S04 S05",
        "Overlord S04 Movie",
        "Overlord",
        "Overlord S04 token=123",
        &"x".repeat(1025),
    ] {
        assert!(!season_pack(&show, bad), "{bad}");
    }
}

#[cfg_attr(test, test)]
pub fn explicit_season_singles_never_trigger_pack_lookups() {
    let show =
        json!({"kind":"series","title":"Re：从零开始的异世界生活","season":3,"_qualityEpisode":1});
    for tag in ["第三季 - 06", "第三季 第06集", "Season 3 - 06", "S03 - 06"] {
        let title = format!(
            "[Up to 21°C] Re：从零开始的异世界生活 {tag} (B-Global 3840x2160 HEVC AAC MKV)"
        );
        assert_eq!(number(&show, &title), Some(6), "{tag}");
        assert!(!season_pack(&show, &title));
    }
    for tag in [
        "第二季 - 06",
        "第三季 - 06~12",
        "第三季 - 720p",
        "第三季 - 720",
        "第三季 - 480",
        "第三季 - 1080p",
    ] {
        assert_eq!(
            number(&show, &format!("Re：从零开始的异世界生活 {tag}")),
            None
        );
    }
    assert!(season_pack(
        &show,
        "[Group][Re：从零开始的异世界生活 第三季][01-24TV全集+SP]"
    ));
}

#[cfg_attr(test, test)]
pub fn mikan_counts_only_distinct_valid_candidates() {
    let show = json!({"title":"Demo","bgm":42});
    with_http(
        |req| match req.url().path() {
            "/Home/Search" => Ok(Response::new(
                r#"{"bangumiUrl":"https://mikanani.me/Home/Bangumi/0"}
                /Home/Bangumi/31 /Home/Bangumi/031 /Home/Bangumi/31
                /Home/Bangumi/12 /Home/Bangumi/55 /Home/Bangumi/7
                <a href="/Home/Bangumi/8">Demo</a> /Home/Bangumi/6"#,
            )
            .into()),
            "/Home/Bangumi/31" | "/Home/Bangumi/12" | "/Home/Bangumi/55" | "/Home/Bangumi/7" => {
                Ok(Response::new("https://bgm.tv/subject/421/").into())
            }
            "/Home/Bangumi/8" => Ok(Response::new("https://bgm.tv/subject/42/").into()),
            "/RSS/Bangumi" => {
                assert_eq!(req.url().query(), Some("bangumiId=8"));
                Ok(Response::new(format!(
                    "<rss><channel><item><title>Demo</title><link>https://mikanani.me/Download/1/{}.torrent</link></item></channel></rss>",
                    "a".repeat(40)
                ))
                .into())
            }
            path => panic!("unexpected lookup: {path}"),
        },
        || {
            let items = mikan(&show).unwrap();
            assert_eq!(items.len(), 1);
            assert_eq!(items[0]["title"], "Demo");
            assert!(mikan(&json!({"title":"Demo","bgm":43})).unwrap().is_empty());
        },
    );
    with_http(
        |req| {
            assert_eq!(req.url().path(), "/Home/Search");
            Ok(Response::new(
                "/Home/Bangumi/0 /Home/Bangumi/000 /Home/Bangumi/-3 /Home/Bangumi/5x /Home/Bangumi/18446744073709551616",
            )
            .into())
        },
        || assert!(mikan(&show).unwrap().is_empty()),
    );
    with_http(
        |req| match req.url().path() {
            "/Home/Search" => Ok(Response::new("/Home/Bangumi/8").into()),
            "/Home/Bangumi/8" => Ok(Response::builder().status(302).body("").unwrap().into()),
            path => panic!("unexpected lookup: {path}"),
        },
        || assert_eq!(mikan(&show), Err("来源 HTTP 302，拒绝重定向")),
    );
}

#[cfg_attr(test, test)]
pub fn mikan_distinguishes_season_from_range_start() {
    for (suffix, ep, range) in [
        ("Season 2 - 12 [1080p]", 12, None),
        ("Season 2 [01-12]", 1, Some("1-12")),
        ("Season 2 [00-12]", 0, None),
        ("Season 2 [12-01]", 0, None),
        ("Season 2 [01-101]", 0, None),
        ("S 2 - 07 [1080p]", 7, None),
    ] {
        let xml = format!(
            "<rss><channel><item><title>Demo {suffix}</title><link>https://mikanani.me/Download/1/{}.torrent</link></item></channel></rss>",
            "a".repeat(40)
        );
        let rows = crate::feeds::parse(xml.as_bytes()).unwrap();
        assert_eq!(rows[0]["ep"], ep);
        assert_eq!(rows[0]["episodeRange"].as_str(), range);
    }
}

#[cfg_attr(test, test)]
pub fn filters_aliases_and_bounds_the_number_of_queries() {
    let doc = json!({"id":88, "type":2, "infobox":[
        {"key":"作者","value":"Unrelated"},
        {"key":"别名","value":[{"v":"Show: Winter"},{"v":"中文: Star"},{"v":"Blue Lake: Dawn"},{"v":"blue lake"},{"v":"123"},{"v":"Title"},{"v":"Final"},{"v":"Too Many"}]}
    ]});
    assert!(aliases(&json!({}), &doc).is_empty());
    let mut show = json!({"_qualityBgm":88, "season":2, "qualityTitle":"123"});
    assert_eq!(
        aliases(&show, &doc),
        [
            "Show: Winter",
            "中文: Star",
            "Blue Lake: Dawn",
            "Blue Lake",
            "Title",
            "Final"
        ]
    );
    show["season"] = json!(1);
    show["qualityTitle"] = json!("中文 第一季");
    show["qualityOriginal"] = json!("Blue Lake");
    let mut alternate =
        json!({"id":88,"type":1,"infobox":[{"key":"英文名","value":"Different Lake: Dawn"}]});
    assert_eq!(aliases(&show, &alternate), ["中文 第一季", "Blue Lake"]);
    alternate["type"] = json!(2);
    assert_eq!(
        aliases(&show, &alternate),
        ["中文 第一季", "Blue Lake", "Different Lake: Dawn"]
    );
}

#[cfg_attr(test, test)]
pub fn verified_alias_selects_just_the_requested_file_and_limits_pack_lookups() {
    let manifest = two_episodes("Show S02E01", "Show S02E02");
    let hash = torrent_hash(&manifest).unwrap();
    let expected_hash = hash.clone();
    with_http(
        move |req| match req.url().host_str().unwrap() {
            "api.bgm.tv" => {
                reply(json!({"id":42,"type":2,"infobox":[{"key":"英文名","value":"Show"}]}))
            }
            "torrents-csv.com" => {
                let q = req.url().query_pairs().next().unwrap().1;
                if q == "作品" {
                    return reply(json!({"torrents":[]}));
                }
                assert_eq!(q, "Show S02E02");
                let mut hits = vec![];
                for (id, seeds) in [
                    ("a".repeat(40), 0),
                    ("b".repeat(40), 1),
                    ("c".repeat(40), 1),
                    ("d".repeat(40), 1),
                    (hash.clone(), 3),
                    ("e".repeat(40), 1),
                ] {
                    hits.push(json!({"name":"Show S02 [1080p]","infohash":id,"seeders":seeds,"size_bytes":5000000}));
                }
                reply(json!({"torrents":hits}))
            }
            "itorrents.net" => {
                let path = req.url().path();
                if path.starts_with("/torrent/B") {
                    return Err("来源 HTTP 404");
                }
                if path.starts_with("/torrent/C") {
                    return Ok(Response::new("de").into());
                }
                assert!(
                    path.starts_with("/torrent/D")
                        || path == format!("/torrent/{}.torrent", hash.to_ascii_uppercase())
                );
                Ok(Response::new(manifest.clone()).into())
            }
            _ => panic!("{}", req.url()),
        },
        || {
            let mut show = json!({"kind":"series","title":"作品","season":2,"_qualityBgm":42,"_qualityEpisode":2});
            let hits = search(crate::Sources::default(), "", &mut show).unwrap();
            assert_eq!(hits.len(), 1);
            assert_eq!(hits[0]["matchName"], "Show");
            assert_eq!(hits[0]["episodeFile"]["digest"], expected_hash);
            assert_eq!(hits[0]["episodeFile"]["path"], "Show/Show S02E02.mkv");
            assert_eq!(hits[0]["size"], 1_234_567);
        },
    );
}

#[cfg_attr(test, test)]
pub fn translates_pack_and_index_failures_without_leaking_transport_details() {
    with_http(
        |_| Err("来源请求超时"),
        || assert_eq!(indexed("Show"), Err("Torrents.csv 请求超时")),
    );
    for (error, message) in [
        ("来源 HTTP 302，拒绝重定向", "合集清单 HTTP 302，拒绝重定向"),
        ("来源 HTTP 404", "合集清单 HTTP 404"),
        ("来源请求超时", "合集清单请求超时"),
        ("来源连接失败", "合集清单连接失败"),
        ("来源 HTTP 403", "来源 HTTP 403"),
        ("private details", "合集清单暂时不可用"),
    ] {
        with_http(
            move |req| match req.url().host_str().unwrap() {
                "torrents-csv.com" => {
                    reply(json!({"torrents":[{"name":"Show S02","infohash":"f".repeat(40)}]}))
                }
                "itorrents.net" => Err(error),
                _ => panic!("{}", req.url()),
            },
            || {
                let mut show =
                    json!({"kind":"series","title":"Show","season":2,"_qualityEpisode":1});
                assert_eq!(
                    search(crate::Sources::default(), "", &mut show),
                    Err(message)
                );
            },
        );
    }
}

#[cfg_attr(test, test)]
pub fn split_season_preserves_verified_feed_episode() {
    for split in [true, false] {
        with_http(
            move |req| match req.url().path() {
                "/rss/anime.xml" => {
                    let rss = "<rss><channel><item><episode>13</episode></item></channel></rss>";
                    Ok(Response::new(rss).into())
                }
                "/Home/Search" => Ok(Response::new("empty").into()),
                "/api/anime/groups" if !split => reply(json!({"data":{"seriesNumberMap":[
                    {"seriesFrom":13,"seriesTo":24,"episodeFrom":1}
                ]}})),
                _ => panic!("{}", req.url()),
            },
            || {
                let show = json!({"title":"Show","bgm":42,"automatic":true,"_qualitySplit":split,"feeds":[{"url":crate::model::feed(42)}]});
                let (rows, errors) = crate::feeds::releases(None, &show);
                assert!(errors.is_empty(), "{errors:?}");
                assert_eq!(rows[0]["ep"], if split { 13 } else { 1 });
            },
        );
    }
}
