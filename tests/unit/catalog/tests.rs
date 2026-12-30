use super::{
    anime, decimal_series, discover, english, episode_names, film, label, maze_by_imdb, season,
    seasons, series_aliases, terms, unique_id, videos, wiki, wikidata_api,
};
use crate::support::{reply, with_env, with_http};
use axum::http::Response;
use serde_json::{Value, json};
use std::collections::{BTreeMap, BTreeSet};

const REMOTE: &[(&str, &str)] = &[
    ("MYMEDIA_METADATA_URL", "https://metadata.test"),
    ("MYMEDIA_METADATA_TOKEN", "secret"),
];
fn responding<T>(value: Value, body: impl FnOnce() -> T) -> T {
    with_http(
        move |r| {
            if r.url().host_str() == Some("metadata.test") {
                assert_eq!(r.headers()["connect-protocol-version"], "1");
                reply(json!({"resultJson":value.to_string()}))
            } else {
                reply(value.clone())
            }
        },
        body,
    )
}

#[cfg_attr(test, test)]
pub fn search_terms_preserve_cjk_numbers_and_reject_ambiguous_decimal_prefixes() {
    for (raw, clean) in [
        ("King’s （ＴＶ）", "Kings TV"),
        ("第-三 季-2 部", "第三季2部"),
        ("猫 Anime", "猫 Anime"),
        ("12 Cats", "12 Cats"),
        ("!", ""),
    ] {
        assert_eq!(terms(raw), clean);
    }
    assert_eq!(decimal_series("２．５次元").as_deref(), Some("2.5"));
    for q in [
        "12",
        "12345.1季",
        "a.1季",
        "1.季",
        "1.2345季",
        "1.2.3季",
        "1.2 season",
    ] {
        assert_eq!(decimal_series(q), None);
    }
}
pub fn provider_labels_follow_discovery_configuration() {
    assert_eq!(label("movie"), "Wikidata");
    assert_eq!(label("series"), "TVmaze");
    with_env(&[("TMDB_API_KEY", "key")], || {
        assert_eq!(label("series"), "TMDB");
        assert_eq!(label("movie"), "TMDB");
    });
    with_env(&[("MYMEDIA_METADATA_TMDB", "1")], || {
        assert_eq!(label("movie"), "Wikidata");
    });
}

fn claim(value: Value) -> Value {
    json!({"mainsnak":{"datavalue":{"value":value}}})
}
fn movie() -> Value {
    json!({"id":"Q1","labels":{"zh":{"value":"影片"},"en":{"value":"Film"}},"claims":{
    "P31":[claim(json!({"id":"Q11424"}))],
    "P1476":[claim(json!({})),claim(json!({"text":"影片"})),claim(json!({"text":"Original"}))],
    "P577":[claim(json!({"precision":8,"time":"+1899"})),claim(json!({"precision":11,"time":"+2012-12-03"})),claim(json!({"precision":9,"time":"+2008"})),claim(json!({"precision":12,"time":"+1221"}))]
    }})
}
#[cfg_attr(test, test)]
pub fn wikidata_validates_classes_original_titles_year_and_english_match() {
    assert_eq!(wikidata_api(), "https://www.wikidata.org/w/api.php");
    with_env(&[("MYMEDIA_TEST_WIKI_PORT", "17890")], || {
        assert_eq!(
            wikidata_api(),
            if cfg!(debug_assertions) {
                "http://127.0.0.1:17890/wikidata/w/api.php"
            } else {
                "https://www.wikidata.org/w/api.php"
            }
        );
    });
    let mut m = movie();
    let show = film(&m).unwrap();
    assert_eq!(
        show,
        json!({"kind":"movie","ref":"wikidata:Q1","title":"影片","year":2008,"originalTitle":"Original"})
    );
    responding(json!({"entities":{"Q1":m}}), || {
        assert_eq!(
            english(crate::Sources::default(), &show).as_deref(),
            Some("Film")
        );
        let mut edited = show.clone();
        edited["title"] = json!("Other");
        assert_eq!(
            english(crate::Sources::default(), &edited).as_deref(),
            Some("Film")
        );
        for wrong in ["Different", ""] {
            edited["originalTitle"] = json!(wrong);
            assert_eq!(english(crate::Sources::default(), &edited), None);
        }
        for wrong in [0, 2009] {
            let mut edited = show.clone();
            edited["year"] = json!(wrong);
            assert_eq!(english(crate::Sources::default(), &edited), None);
        }
    });
    m["claims"]["P1476"] = json!([]);
    assert_eq!(film(&m).unwrap()["originalTitle"], "Film");
    m["labels"]["en"] = Value::Null;
    responding(json!({"entities":{"Q1":m}}), || {
        assert_eq!(english(crate::Sources::default(), &show), None)
    });
    m["id"] = json!("Q2");
    responding(json!({"entities":{"Q1":m}}), || {
        assert_eq!(english(crate::Sources::default(), &show), None)
    });
    m["claims"]["P31"][0]["rank"] = json!("deprecated");
    assert_eq!(film(&m), None);
}
#[cfg_attr(test, test)]
pub fn wiki_search_filters_bad_references_and_handles_people_and_credits() {
    for (op, predicate) in [
        (
            json!({"op":"wiki_people"}),
            "inlabel:\"Q9\" haswbstatement:P31=Q5",
        ),
        (
            json!({"op":"wiki_credits","director":true}),
            "haswbstatement:P57=Q9",
        ),
        (
            json!({"op":"wiki_credits","director":false}),
            "haswbstatement:P161=Q9",
        ),
        (
            json!({"op":"wiki_movies"}),
            "\"Q9\" haswbstatement:P31=Q11424",
        ),
    ] {
        with_http(
            move |req| {
                let q = req.url().query_pairs().collect::<BTreeMap<_, _>>();
                match q["action"].as_ref() {
                    "query" => {
                        assert!(q["srsearch"].starts_with(predicate));
                        reply(
                            json!({"query":{"search":[{"title":"Q1"},{"title":"Q2"},{"title":"Q3"},{"title":"Q0"},{"title":"bad"}]}}),
                        )
                    }
                    "wbgetentities" => {
                        assert_eq!(q["ids"], "Q1|Q2|Q3");
                        assert_eq!(q["props"], "labels|claims|descriptions");
                        reply(
                            json!({"entities":{"Q1":movie(),"Q2":{"id":"Q2"},"Q3":{"id":"Q4","claims":{}}}}),
                        )
                    }
                    _ => panic!("{}", req.url()),
                }
            },
            || {
                assert_eq!(
                    wiki(crate::Sources::default(), "Q9", op).unwrap(),
                    vec![movie()]
                )
            },
        );
    }
    let ids = json!({"claims":{"P":[claim(Value::Null),claim(json!("123")),claim(json!("123"))]}});
    assert_eq!(unique_id(&ids, "P", r"^\d+$"), Some("123"));
    let conflict = json!({"claims":{"P":[claim(json!("123")),claim(json!("456"))]}});
    assert_eq!(unique_id(&conflict, "P", r"^\d+$"), None);
    assert_eq!(unique_id(&ids, "P", "^X$"), None);
}
pub fn imdb_lookup_requires_tvmaze_redirect_and_accepts_remote_results(
    sources: fn() -> crate::Sources,
) {
    with_http(
        |_| Err("offline"),
        || assert_eq!(maze_by_imdb(sources(), "tt1234567"), Err("TVmaze 暂不可用")),
    );
    responding(json!({}), || {
        assert_eq!(maze_by_imdb(sources(), "tt1234567"), Err("TVmaze 编号无效"))
    });
    for (location, expected) in [
        ("https://api.tvmaze.com/shows/23", Ok(23)),
        ("https://other.test/shows/23", Err("TVmaze 编号无效")),
    ] {
        with_http(
            move |_| {
                Ok(Response::builder()
                    .status(301)
                    .header("location", location)
                    .body("")
                    .unwrap()
                    .into())
            },
            || assert_eq!(maze_by_imdb(sources(), "tt1234567"), expected),
        );
    }
    with_env(REMOTE, || {
        responding(json!({"id":23}), || {
            assert_eq!(maze_by_imdb(sources(), "tt1234567"), Ok(23))
        })
    });
}

fn series(maze: &str, imdb: &str, english: &str, start: i64) -> Value {
    let mut v = json!({"aliases":{"zh-hant":[{"value":"劇集"}]},"labels":{"en":{"value":english}},"claims":{"P31":[claim(json!({"id":"Q5398426"}))]}});
    if !maze.is_empty() {
        v["claims"]["P8600"] = json!([claim(json!(maze))]);
    }
    if !imdb.is_empty() {
        v["claims"]["P345"] = json!([claim(json!(imdb))]);
    }
    if start != 0 {
        v["claims"]["P580"] = json!([claim(json!({"time":format!("+{start}")}))]);
    }
    v
}
fn aliases(
    sources: fn() -> crate::Sources,
    items: Vec<Value>,
    responses: Vec<Value>,
) -> Vec<Value> {
    let mut search = vec![];
    let mut entities = json!({});
    for (i, mut item) in items.into_iter().enumerate() {
        let id = format!("Q{}", i + 1);
        search.push(json!({"title":id}));
        item["id"] = json!(id);
        entities[&id] = item;
    }
    let mut responses = responses.into_iter();
    with_env(REMOTE, || {
        with_http(
            move |r| {
                let body: Value =
                    serde_json::from_slice(r.body().unwrap().as_bytes().unwrap()).unwrap();
                assert_eq!(
                    r.url().path(),
                    "/mymedia.metadata.v1.MetadataService/Subscription"
                );
                let body: Value =
                    serde_json::from_str(body["queryJson"].as_str().unwrap()).unwrap();
                let result = |v: Value| reply(json!({"resultJson":v.to_string()}));
                match body["op"].as_str().unwrap() {
                    "wiki_series" => result(json!({"query":{"search":search}})),
                    "wiki_entities" => {
                        assert_eq!(body["aliases"], true);
                        result(json!({"entities":entities}))
                    }
                    "maze_show" | "maze_lookup" | "maze_shows" => {
                        let value = responses.next().expect("excess TVmaze request");
                        if value.is_null() {
                            Err("offline")
                        } else {
                            result(value)
                        }
                    }
                    _ => panic!("{body}"),
                }
            },
            || series_aliases(sources(), "剧集", 3).unwrap(),
        )
    })
}
pub fn series_alias_resolution_checks_class_ids_title_and_limits_external_lookups(
    sources: fn() -> crate::Sources,
) {
    let mut unrelated = series("1", "", "", 0);
    unrelated["aliases"] = json!({});
    let results = aliases(
        sources,
        vec![
            movie(),
            unrelated,
            series("bad", "", "", 0),
            series("", "", "", 0),
            series("", "", "Test", 0),
            series("1", "tt1234567", "", 2011),
            series("2", "", "", 0),
            series("3", "", "", 0),
        ],
        vec![
            json!({"id":1,"name":"One","premiered":null}),
            json!({"id":2,"name":"Two","premiered":"2012-02-02"}),
        ],
    );
    assert_eq!(results.len(), 2);
    assert_eq!(results[0]["year"], 2011);
    assert_eq!(results[0]["season"], 3);
    assert_eq!(results[0]["title"], "劇集");
    assert_eq!(results[1]["year"], 2012);
    assert_eq!(results[1]["ref"], "tvmaze:2");
}
pub fn series_alias_resolution_skips_errors_ambiguous_titles_and_wrong_ids(
    sources: fn() -> crate::Sources,
) {
    let by_english = series("", "", "Test", 2011);
    let matches = json!([{"show":{"id":1,"name":"Other","premiered":"2011"}},{"show":{"id":2,"name":"Test","premiered":"2010"}},{"show":{"id":3,"name":"test","premiered":"2011"}}]);
    let results = aliases(
        sources,
        vec![by_english.clone(), by_english],
        vec![matches, json!([])],
    );
    assert_eq!(results.len(), 1);
    assert_eq!(results[0]["ref"], "tvmaze:3");
    assert!(
        aliases(
            sources,
            vec![series("1", "", "", 0), series("2", "", "", 0)],
            vec![Value::Null, json!({"id":3})]
        )
        .is_empty()
    );
    let by_imdb = series("", "tt1234567", "", 2010);
    for actual in [Value::Null, json!("tt7654321")] {
        assert!(
            aliases(
                sources,
                vec![by_imdb.clone(), by_imdb.clone()],
                vec![
                    json!({"id":0}),
                    json!({"id":1}),
                    json!({"id":1,"externals":{"imdb":actual},"premiered":"2010"})
                ]
            )
            .is_empty()
        );
    }
    let hit = json!({"id":1,"externals":{"imdb":"tt1234567"},"name":"Test","premiered":"2011"});
    let results = aliases(
        sources,
        vec![by_imdb, series("1", "tt1234567", "", 2011)],
        vec![json!({"id":1}), hit.clone(), hit],
    );
    assert_eq!(results.len(), 1);
    assert_eq!(results[0]["year"], 2011);
}
pub fn remote_video_search_rejects_partial_or_mismatched_results_and_deduplicates(
    sources: fn() -> crate::Sources,
) {
    with_env(REMOTE, || {
        for invalid in [
            json!({}),
            json!({"notes":["offline"],"candidates":[]}),
            json!({"candidates":[{"provider":"tmdb"}]}),
            json!({"candidates":[null]}),
        ] {
            responding(invalid, || {
                assert!(videos(sources(), "movie", "film", 1).is_err())
            });
        }
        responding(json!({"candidates":[]}), || {
            assert!(videos(sources(), "movie", "film", 1).unwrap().is_empty())
        });
        let row = json!({"provider":"wikidata","id":"Q123","title":"影片","year":2008,"original_title":"Title"});
        responding(json!({"candidates":[row,row]}), || {
            let rows = videos(sources(), "movie", "film", 1).unwrap();
            assert_eq!(rows.len(), 1);
            assert_eq!(rows[0]["ref"], "wikidata:Q123");
            assert_eq!(rows[0]["originalTitle"], "Title");
        });
    });
}
pub fn remote_search_rejects_bad_ids_and_preserves_films_with_unusable_years(
    sources: fn() -> crate::Sources,
) {
    with_env(REMOTE, || {
        for (kind, provider, bad_id) in [
            ("movie", "wikidata", json!("8")),
            ("movie", "wikidata", json!("Q0001")),
            ("movie", "wikidata", json!("Q1234567890123")),
            ("series", "tvmaze", json!("Q1")),
            ("series", "tvmaze", json!(1)),
        ] {
            responding(
                json!({"candidates":[{"provider":provider,"id":bad_id,"title":"Orbit"}]}),
                || {
                    assert_eq!(
                        videos(sources(), kind, "Orbit", 1),
                        Err("元数据服务返回的作品来源或编号不匹配")
                    );
                },
            );
        }
        for year in [
            json!(1800),
            json!(2200),
            json!(2008.5),
            json!("2008"),
            Value::Null,
        ] {
            responding(
                json!({"candidates":[{
                    "provider":"wikidata","id":"Q12","title":"星","original_title":"Orbit",
                    "year":year,"cover_url":"https://unknown"
                }]}),
                || {
                    let rows = videos(sources(), "movie", "Orbit", 1).unwrap();
                    assert_eq!(rows[0]["year"], 0);
                    assert_eq!(rows[0]["originalTitle"], "Orbit");
                    assert_eq!(rows[0]["image"], "");
                },
            );
        }
    });
}

#[cfg_attr(test, test)]
pub fn direct_search_maps_tvmaze_wikidata_and_tmdb_excluding_adult_titles() {
    with_http(
        |r| {
            let query = r.url().query_pairs().collect::<BTreeMap<_, _>>();
            match r.url().path() {
                "/search/shows" => {
                    reply(json!([{"show":{"id":1,"name":"Test","premiered":"2009-05-05"}}]))
                }
                "/w/api.php" if query["action"] == "query" => {
                    assert!(query["srsearch"].contains("P31=Q11424"));
                    reply(json!({"query":{"search":[{"title":"Q1"}]}}))
                }
                "/w/api.php" => reply(json!({"entities":{"Q1":movie()}})),
                "/3/search/movie" => reply(
                    json!({"results":[{"adult":true,"id":2,"title":"Adult"},{"id":3,"title":"Film","release_date":"2010-08-08"}]}),
                ),
                "/3/search/tv" => {
                    reply(json!({"results":[{"id":4,"name":"Show","first_air_date":"2021-07-07"}]}))
                }
                _ => panic!("{}", r.url()),
            }
        },
        || {
            assert_eq!(
                videos(crate::Sources::default(), "series", "Test", 1).unwrap()[0]["year"],
                2009
            );
            assert_eq!(
                videos(crate::Sources::default(), "movie", "Film", 1).unwrap()[0]["year"],
                2008
            );
            with_env(&[("TMDB_API_KEY", "key")], || {
                let rows = videos(crate::Sources::default(), "movie", "Film", 1).unwrap();
                assert_eq!(rows.len(), 1);
                assert_eq!(rows[0]["year"], 2010);
                assert_eq!(
                    videos(crate::Sources::default(), "series", "Show", 1).unwrap()[0]["year"],
                    2021
                );
            });
        },
    );
}

#[cfg_attr(test, test)]
pub fn anime_calendar_filters_bad_entries_and_handles_season_and_id_queries() {
    assert!(anime(crate::Sources::default(), "", &json!("invalid")).is_err());
    assert!(anime(crate::Sources::default(), "", &json!(1)).is_err());
    with_http(
        |r| {
            let query = r.url().query_pairs().collect::<BTreeMap<_, _>>();
            if !query.contains_key("season") {
                assert!(
                    query.get("bgmId").is_some_and(|id| id == "42")
                        || query.get("query").is_some_and(|q| q == "Title")
                );
            }
            reply(json!({"ok":true,"data":{"byWeekday":[{"animes":[
            {"kind":"MOVIE","bgmId":1,"title":{"primary":"Ignore"}},
            {"kind":"OVA","bgmId":2,"title":{"primary":"OVA"}},
            {"kind":"TV","bgmId":0,"title":{"primary":"Ignore"}},
            {"kind":"TV","bgmId":3,"title":{}},
            {"kind":"TV","bgmId":42,"title":{"chinese":"标题","japanese":"Title"},"weekday":0,"rssReleaseCount":0,"scheduleStatus":"scheduled","airingAt":0},
            {"kind":"TV","bgmId":43,"title":{"primary":"Next"},"rssReleaseCount":5,"scheduleStatus":"scheduled","airingAt":9223372036854775807_i64}
            ]}]}}))
        },
        || {
            let rows = anime(crate::Sources::default(), "", &Value::Null).unwrap();
            assert_eq!(rows.len(), 2);
            assert_eq!(rows[0]["day"], 7);
            assert_eq!(rows[0]["title"], "标题");
            assert_eq!(rows[0]["airTime"], "08:00");
            assert_eq!(rows[0]["resourceStatus"], "暂无资源");
            assert_eq!(rows[1]["resourceStatus"], "5 条资源");
            assert!(rows[1].get("airTime").is_none());
            for query in ["bgm:42", "https://anibt.net/anime/42", "Title"] {
                assert_eq!(
                    anime(crate::Sources::default(), query, &Value::Null).unwrap()[0]["title"],
                    "OVA"
                );
            }
        },
    );
}
#[cfg_attr(test, test)]
pub fn anime_fallback_preserves_explicit_empty_seasons_and_encodes_search_path() {
    responding(json!({"ok":true,"data":{"byWeekday":[]}}), || {
        assert!(
            anime(crate::Sources::default(), "Test", &json!(1))
                .unwrap()
                .is_empty()
        );
    });
    with_http(
        |r| match r.url().path() {
            "/api/seasons/anime" => reply(json!({"ok":true})),
            "/search/subject/A%2FB" => reply(
                json!({"list":[{"type":1},{"type":2,"id":3,"name":"Original","name_cn":"标题"}]}),
            ),
            "/calendar" => reply(json!([])),
            _ => panic!("{}", r.url()),
        },
        || {
            assert_eq!(
                anime(crate::Sources::default(), "A/B", &Value::Null).unwrap()[0]["title"],
                "标题"
            );
            assert!(
                anime(crate::Sources::default(), "", &Value::Null)
                    .unwrap()
                    .is_empty()
            );
        },
    );
    let current = chrono::Utc::now() + chrono::Duration::hours(8);
    let season = i64::from(chrono::Datelike::year(&current)) * 4
        + i64::from(chrono::Datelike::month0(&current) / 3);
    responding(json!({"ok":false}), || {
        assert!(anime(crate::Sources::default(), "", &json!(season)).is_err())
    });
    with_http(
        |_| Err("offline"),
        || {
            assert_eq!(
                anime(crate::Sources::default(), "", &json!(season)),
                Err("该季度新番暂时不可用，请稍后重试")
            )
        },
    );
}

#[cfg_attr(test, test)]
pub fn discover_enforces_limits_and_private_media_and_supports_gateway_fixtures() {
    for bad in [
        json!({}),
        json!({"kind":"books"}),
        json!({"kind":"series","season":0}),
        json!({"kind":"series","season":"1"}),
        json!({"kind":"movie","q":"x".repeat(121)}),
        json!({"kind":"movie","q":"a\tb"}),
        json!({"kind":"av","q":"demo-123"}),
    ] {
        assert!(discover(crate::Sources::default(), &bad).is_err(), "{bad}");
    }
    assert_eq!(
        discover(crate::Sources::default(), &json!({"kind":"movie","q":"  "})).unwrap(),
        json!([])
    );
    with_env(&[("MYMEDIA_TEST_GATEWAY", "1")], || {
        let results = discover(
            crate::Sources::default(),
            &json!({"kind":"series","q":"Test","season":2}),
        )
        .unwrap();
        assert_eq!(results[0]["season"], 2);
        assert_eq!(
            season(crate::Sources::default(), &results[0]).unwrap(),
            (3, BTreeSet::from([1, 2]))
        );
        assert_eq!(
            seasons(crate::Sources::default(), "tvmaze:456").unwrap(),
            vec![1, 2]
        );
    });
}
#[cfg_attr(test, test)]
pub fn discover_normalizes_queries_and_filters_decimal_series_by_exact_name() {
    with_http(
        |r| {
            let query = r.url().query_pairs().collect::<BTreeMap<_, _>>();
            match r.url().path() {
                "/api/seasons/anime" => reply(
                    json!({"ok":true,"data":{"byWeekday":[{"animes":[{"bgmId":42,"title":{"primary":"動畫"}}]}]}}),
                ),
                "/search/shows" if query["q"] == "2.5" => reply(json!([
                {"show":{"id":1,"name":"2.5","premiered":"2020"}},
                {"show":{"id":2,"name":"Title","original_name":"2.5","premiered":"2020"}},
                {"show":{"id":3,"name":"2.51","premiered":"2020"}}
                ])),
                "/search/shows" => reply(json!([])),
                "/w/api.php" => reply(json!({"query":{"search":[]}})),
                "/3/search/tv" => reply(json!({"results":[]})),
                _ => panic!("{}", r.url()),
            }
        },
        || {
            assert_eq!(
                discover(
                    crate::Sources::default(),
                    &json!({"kind":"anime","q":"bgm:42"})
                )
                .unwrap()[0]["title"],
                "动画"
            );
            let hits = discover(
                crate::Sources::default(),
                &json!({"kind":"series","q":"2.5次元"}),
            )
            .unwrap();
            assert_eq!(hits.as_array().unwrap().len(), 2);
            assert_eq!(hits[1]["title"], "Title");
            let plain = json!({"kind":"series","q":"Nothing!"});
            assert_eq!(
                discover(crate::Sources::default(), &plain).unwrap(),
                json!([])
            );
            with_env(&[("TMDB_API_KEY", "key")], || {
                assert_eq!(
                    discover(crate::Sources::default(), &plain).unwrap(),
                    json!([])
                )
            });
        },
    );
}

#[cfg_attr(test, test)]
pub fn season_numbers_require_consistent_ids_and_exclude_specials() {
    assert!(seasons(crate::Sources::default(), "invalid").is_err());
    responding(json!({"id":5}), || {
        assert_eq!(
            seasons(crate::Sources::default(), "tmdb:1"),
            Err("剧集编号不匹配")
        );
        assert_eq!(
            seasons(crate::Sources::default(), "tvmaze:1"),
            Err("TVmaze 剧集编号不匹配")
        );
    });
    for bad in [
        json!([{"season_number":1000}]),
        json!([{"season_number":1},{"season_number":1}]),
        json!([{"season_number":1,"id":0}]),
        json!([{"season_number":1,"id":1},{"season_number":2,"id":1}]),
    ] {
        responding(json!({"id":1,"seasons":bad}), || {
            assert_eq!(
                seasons(crate::Sources::default(), "tmdb:1"),
                Err("季号无效或重复")
            )
        });
    }
    responding(
        json!({"id":1,"seasons":[{"season_number":2,"id":5},{"season_number":0},{"season_number":1}]}),
        || {
            assert_eq!(
                seasons(crate::Sources::default(), "tmdb:1").unwrap(),
                vec![1, 2]
            )
        },
    );
    responding(
        json!({"id":1,"_embedded":{"seasons":[{"number":3,"id":2}]}}),
        || {
            assert_eq!(
                seasons(crate::Sources::default(), "tvmaze:1").unwrap(),
                vec![3]
            )
        },
    );
}
#[cfg_attr(test, test)]
pub fn episode_lookup_rejects_wrong_identity_or_duplicate_numbers() {
    for reference in ["broken", "tmdb:unknown"] {
        assert!(season(crate::Sources::default(), &json!({"ref":reference})).is_err());
    }
    let show = json!({"ref":"tmdb:1","season":2});
    for invalid in [
        json!({"id":2}),
        json!({"id":1,"seasons":[{"season_number":2}],"season/2":{"season_number":1,"episodes":[]}}),
        json!({"id":1,"seasons":[{"season_number":2,"id":5}],"season/2":{"season_number":2,"id":6,"episodes":[]}}),
        json!({"id":1,"seasons":[{"season_number":2}],"season/2":{"season_number":2,"episodes":[{"season_number":2,"episode_number":0}]}}),
        json!({"id":1,"seasons":[{"season_number":2}],"season/2":{"season_number":2,"episodes":[{"season_number":2,"episode_number":1},{"season_number":2,"episode_number":1}]}}),
    ] {
        responding(invalid, || {
            assert_eq!(
                season(crate::Sources::default(), &show),
                Err("无法核实该季已播集数，稍后再试")
            )
        });
    }
    responding(json!({"id":1}), || {
        assert_eq!(
            season(crate::Sources::default(), &show).unwrap(),
            (0, BTreeSet::new())
        );
        assert_eq!(
            season(
                crate::Sources::default(),
                &json!({"ref":"tvmaze:1","season":1})
            )
            .unwrap(),
            (0, BTreeSet::new())
        );
    });
}
#[cfg_attr(test, test)]
pub fn tmdb_season_combines_fallback_detail_and_only_counts_closed_or_finale_seasons() {
    let show = json!({"ref":"tmdb:1","season":1});
    with_http(
        |r| match r.url().path() {
            "/3/tv/1" => reply(
                json!({"id":1,"seasons":[{"season_number":1,"id":3,"episode_count":2}],"status":"Ended"}),
            ),
            "/3/tv/1/season/1" => reply(json!({"id":3,"season_number":1,"episodes":[
            {"season_number":2},{"season_number":1,"show_id":4},{"season_number":1,"episode_type":"special"},
            {"season_number":1,"episode_number":1,"name":"Pilot","show_id":1,"air_date":"2000-01-01"},
            {"season_number":1,"episode_number":2,"air_date":"2999-01-01"}
            ]})),
            _ => panic!("{}", r.url()),
        },
        || {
            assert_eq!(
                season(crate::Sources::default(), &show).unwrap(),
                (2, BTreeSet::from([1]))
            );
            assert_eq!(
                episode_names(crate::Sources::default(), &show).unwrap(),
                BTreeMap::from([(1, "Pilot".to_owned())])
            );
        },
    );
    for (status, kind, n, count, total) in [
        ("Canceled", "standard", 1, 0, 1),
        ("Ongoing", "standard", 1, 1, 0),
        ("Ongoing", "finale", 1, 1, 1),
        ("Ended", "standard", 2, 2, 0),
        ("Ended", "standard", 1, 2, 0),
    ] {
        responding(
            json!({"id":1,"status":status,"seasons":[{"season_number":1,"episode_count":count}],"season/1":{"season_number":1,"episodes":[{"season_number":1,"episode_number":n,"episode_type":kind}]}}),
            || assert_eq!(season(crate::Sources::default(), &show).unwrap().0, total),
        );
    }
}
#[cfg_attr(test, test)]
pub fn tvmaze_season_uses_air_timestamp_before_date_and_obeys_series_end_date() {
    let show = json!({"ref":"tvmaze:3","season":2});
    for (status, end, total) in [
        ("Running", "2999-01-01", 0),
        ("Ended", "2999-01-01", 3),
        ("Running", "2000-01-01", 3),
    ] {
        with_http(
            move |r| match r.url().path() {
                "/shows/3" => reply(
                    json!({"id":3,"status":status,"_embedded":{"seasons":[{"number":2,"id":123,"episodeOrder":3,"endDate":end}]}}),
                ),
                "/seasons/123/episodes" => reply(json!([
                {"season":2,"type":"special"},
                {"season":2,"type":"regular","number":1,"airstamp":"2000-01-01T00:00:00Z"},
                {"season":2,"type":"regular","number":2,"airdate":"2000-01-02"},
                {"season":2,"type":"regular","number":3,"airstamp":"2999-01-01T00:00:00Z","airdate":"2000-01-03"}
                ])),
                _ => panic!("{}", r.url()),
            },
            || {
                assert_eq!(
                    season(crate::Sources::default(), &show).unwrap(),
                    (total, BTreeSet::from([1, 2]))
                )
            },
        );
    }
}

#[cfg_attr(test, test)]
pub fn tmdb_search_propagates_provider_outages() {
    with_env(&[("TMDB_API_KEY", "key")], || {
        with_http(
            |_| Err("offline"),
            || {
                assert_eq!(
                    videos(crate::Sources::default(), "movie", "Film", 1),
                    Err("offline")
                );
            },
        )
    });
}

#[cfg_attr(test, test)]
pub fn only_an_exact_unambiguous_original_can_create_a_subscription() {
    for invalid in [
        json!({}),
        json!({"originalTitle":"x".repeat(121)}),
        json!({"originalTitle":"X\nX"}),
        json!({"originalTitle":"X","kind":5}),
        json!({"originalTitle":"X","kind":"unknown"}),
        json!({"originalTitle":"X","year":-1}),
        json!({"originalTitle":"X","season":0}),
    ] {
        assert!(super::resolve_original(&invalid, &|_| panic!()).is_err());
    }
    assert_eq!(
        super::resolve_original(&json!({"originalTitle":"Demo"}), &|_| Err("down")),
        Err("down")
    );
    let dated=super::resolve_original(&json!({"originalTitle":"X","year":2020,"kind":"movie"}),&|_|Ok(json!([{"title":"X","kind":"series"},{"title":"X","date":"2020-02-01","kind":"movie"}]))).unwrap();
    assert_eq!(dated["date"], "2020-02-01");
    let search = |query: &Value| {
        if query["kind"] == "movie" {
            Ok(json!([
                {"kind":"movie","originalTitle":"Demo Beacon II","ref":"tmdb:3","year":2026},
                {"kind":"movie","originalTitle":"Demo Beacon","ref":"tmdb:1","year":2026},
                {"kind":"movie","originalTitle":"Demo Beacon","ref":"tmdb:2","year":1978}
            ]))
        } else {
            Ok(json!([]))
        }
    };
    assert!(super::resolve_original(&json!({"originalTitle":"Demo Beacon"}), &search).is_err());
    assert!(super::resolve_original(&json!({"originalTitle":"Demo"}), &search).is_err());
    let found = super::resolve_original(
        &json!({"originalTitle":"ＤＥＭＯ   beacon","year":2026}),
        &search,
    )
    .unwrap();
    assert_eq!(found["ref"], "tmdb:1");
    let found =
        super::resolve_original(&json!({"originalTitle":"Demo Beacon II"}), &search).unwrap();
    assert_eq!(found["ref"], "tmdb:3");
}
