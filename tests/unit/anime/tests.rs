use super::{CACHE, localize, metadata, parse_week};
use crate::{
    catalog, model, now,
    support::{reply, with_env, with_http},
};
use axum::http::Response;
use chrono::{Datelike, Duration, Utc};
use serde_json::{Value, json};

#[test]
fn weekly_slots_keep_original_names_and_specific_episodes() {
    let mut items = parse_week(
        r#"<h2>周三</h2><div class="anibt-weekly-slot"><time>20:01</time><a href="/anime/42"><h3 title="動畫 / アニメ"></h3></a><span>第12集</span><span>播出中</span></div>"#,
    );
    localize(&mut items);
    assert_eq!(items[0]["title"], "动画");
    assert_eq!(items[0]["originalTitle"], "アニメ");
    assert_eq!(items[0]["day"], 3);
    assert_eq!(items[0]["episode"], 12);
    assert_eq!(items[0]["airTime"], "20:01");
}
#[test]
fn weekly_slots_reject_invalid_ids_days_and_ratings() {
    let mut html = String::new();
    for (day, id, title, rating) in [
        ("周八", "7", "first", "9"),
        ("周六", "abc", "second", "3"),
        ("周三", "-1", "third", "0"),
        ("周一", "9", "", "8"),
        ("周五", "5", "kept", "10"),
        ("周日", "6", "also kept", "11"),
    ] {
        html.push_str(&format!(r#"<h2>{day}</h2><div class="anibt-weekly-slot"><a href="/anime/{id}"><h3 title="{title}"></h3></a>
 <img src="https://r2.anibt.net/{id}.png"><span class="anibt-poster-rating" title="评分 {rating}"></span></div>"#));
    }
    html.push_str(r#"<div class="anibt-weekly-slot"><a href="/anime/7">no title</a></div>"#);
    let items = parse_week(&html);
    assert_eq!(items.len(), 2);
    assert_eq!(items[0]["rating"], 10.0);
    assert_eq!(items[0]["image"], "https://r2.anibt.net/5.png");
    assert_eq!(items[1]["day"], 7);
    assert!(items[1].get("rating").is_none());
}

#[test]
fn calendar_falls_back_then_caches_weekly_slots_and_merges_current_season() {
    let now = Utc::now() + Duration::hours(8);
    let current = i64::from(now.year()) * 4 + i64::from(now.month0() / 3);
    let mut attempts = 0;
    *CACHE.lock().unwrap() = (0, vec![]);
    with_http(
        move |r| match r.url().path() {
            "/" => {
                attempts += 1;
                let page = match attempts {
                    1 => "",
                    2 => {
                        r#"<h2>周二</h2>
 <div class="anibt-weekly-slot"><a href="/anime/1"><h3 title="一"></h3></a></div>
 <div class="anibt-weekly-slot"><a href="/anime/2"><h3 title="二"></h3></a><span>第3集</span></div>
 <div class="anibt-weekly-slot"><a href="/anime/3"><h3 title="三"></h3></a></div>"#
                    }
                    _ => panic!("weekly slots should be cached"),
                };
                Ok(Response::new(page).into())
            }
            "/calendar" => reply(
                json!([{"items":[{"id":4,"type":2,"name":"四","images":{"large":"http://img.test/4"}}]}]),
            ),
            "/api/seasons/anime" => reply(json!({"ok":true,"data":{"byWeekday":[{"animes":[
            {"bgmId":1,"kind":"TV","title":{"primary":"一"},"cover":"https://r2.anibt.net/1.png"},
            {"bgmId":2,"kind":"TV","title":{"primary":"二"},"episodes":12},
            {"bgmId":5,"kind":"TV","title":{"primary":"五"}}
            ]}]}})),
            _ => panic!("{}", r.url()),
        },
        || {
            let weekly = json!({"kind":"anime"});
            let fallback = catalog::discover(&weekly).unwrap();
            assert_eq!(fallback[0]["poster"], "https://img.test/4");
            let rows = catalog::discover(&weekly).unwrap();
            assert_eq!(rows[0]["poster"], "https://r2.anibt.net/1.png");
            assert_eq!(rows[1]["total"], 12);
            assert_eq!(rows[2]["total"], 0);
            let season = catalog::discover(&json!({"kind":"anime","season":current})).unwrap();
            assert!(season[0].get("episode").is_none());
            assert_eq!(season[1]["episode"], 3);
            assert_eq!(season[2]["bgm"], 5);
            let following = catalog::discover(&json!({"kind":"anime","season":current+1})).unwrap();
            assert!(following[1].get("episode").is_none());
        },
    );
    *CACHE.lock().unwrap() = (0, vec![]);
}

const TRANSLATION: &[(&str, &str)] = &[
    ("MYMEDIA_TRANSLATION_URL", "https://translation.test/"),
    ("MYMEDIA_TRANSLATION_TOKEN", "secret"),
];
#[test]
fn localization_deduplicates_and_validates_translations() {
    let mut rows = vec![
        json!({"title":"A / あ","originalTitle":"original"}),
        json!({"title":"A / あ"}),
        json!({"title":"B"}),
        json!({"title":"C"}),
        json!({"title":"動畫の","bgm":611884}),
        json!({"title":""}),
        json!({"title":"d".repeat(500)}),
    ];
    with_env(TRANSLATION, || {
        with_http(
            |req| {
                assert_eq!(
                    req.url().as_str(),
                    "https://translation.test/mymedia.translation.v1.TranslationService/Translate"
                );
                assert_eq!(req.headers()["authorization"], "Bearer secret");
                let body: Value =
                    serde_json::from_slice(req.body().unwrap().as_bytes().unwrap()).unwrap();
                assert_eq!(req.headers()["connect-protocol-version"], "1");
                assert_eq!(body["targetLanguage"], "zh-CN");
                assert_eq!(body["texts"], json!(["A / あ", "B", "C"]));
                reply(json!({"translations":[" 動畫 ","日本語の","长".repeat(200)]}))
            },
            || localize(&mut rows),
        )
    });
    assert_eq!(rows[0]["originalTitle"], "original");
    assert_eq!(rows[1]["originalTitle"], "あ");
    assert_eq!(rows[0]["title"], "动画");
    assert_eq!(rows[0]["title"], rows[1]["title"]);
    assert_eq!(rows[2]["title"], "B");
    assert_eq!(rows[3]["title"], "C");
    assert_eq!(rows[4]["title"], "超凡魅力领袖 CHARISMA");
    assert_eq!(rows[5]["title"], "");
    assert_eq!(rows[6]["title"], "d".repeat(500));
}
#[test]
fn localization_preserves_first_title_on_missing_config_or_failed_batch() {
    let mut rows = [json!({"title":"Alpha ／ Beta"})];
    with_env(&TRANSLATION[..1], || localize(&mut rows));
    with_env(TRANSLATION, || {
        with_http(
            |_| reply(json!({"translations":["甲","乙"]})),
            || localize(&mut rows),
        );
        with_http(|_| Err("offline"), || localize(&mut rows));
    });
    assert_eq!(rows[0], json!({"title":"Alpha","originalTitle":"Beta"}));
}
fn show() -> Value {
    model::build(
        &json!({"kind":"anime","title":"第一部","bgm":1}),
        false,
        false,
    )
    .unwrap()
}
#[test]
fn metadata_skips_fresh_completed_and_unidentified_shows() {
    let mut info = json!({});
    for mut item in [json!({}), json!({"bgm":1,"automatic":true,"total":12})] {
        assert!(metadata(&mut item, &mut info).unwrap().is_empty());
    }
    assert_eq!(info, json!({}));
    info["metadata"] = json!(now());
    assert!(metadata(&mut show(), &mut info).unwrap().is_empty());
}
#[test]
fn metadata_filters_episodes_and_validates_successors() {
    with_http(
        |r| match r.url().path() {
            "/v0/subjects/1" => {
                reply(json!({"eps":12,"images":{"common":"https://image.test/main"}}))
            }
            "/v0/episodes" => reply(
                json!({"data":[{},{"sort":2.5,"airdate":"2020-01-01"},{"sort":0,"airdate":"2020-01-01"},{"sort":1,"airdate":"2020-01-01"},{"sort":2,"airdate":"2999-01-01"},{"sort":3,"airdate":"invalid"}]}),
            ),
            "/v0/subjects/1/subjects" => reply(
                json!([{},{"relation":"续集","type":1},{"relation":"续集","type":2,"id":0},{"relation":"续集","type":2,"id":1},{"relation":"续集","type":2,"id":2},{"relation":"续集","type":2,"id":3}]),
            ),
            "/v0/subjects/2" => reply(json!({"platform":"映画"})),
            "/v0/subjects/3" => {
                reply(json!({"platform":"TV","images":{"common":"https://image.test/3"}}))
            }
            _ => panic!("{}", r.url()),
        },
        || {
            let mut v = show();
            v["renew"] = json!(true);
            let mut info = json!({});
            let next = metadata(&mut v, &mut info).unwrap();
            assert_eq!(info["aired"], json!([1]));
            assert!(info["metadata"].is_number());
            assert_eq!(v["total"], 12);
            assert_eq!(v["image"], "https://image.test/main");
            assert_eq!(next.len(), 1);
            assert_eq!(next[0]["bgm"], 3);
            assert_eq!(next[0]["season"], 2);
            assert_eq!(next[0]["feeds"][0]["url"], model::feed(3));
            assert_eq!(next[0]["renew"], false);
            v["season"] = json!(999);
            assert!(metadata(&mut v, &mut json!({})).unwrap().is_empty());
        },
    );
}
#[test]
fn metadata_requires_episode_array_and_skips_unreliable_totals() {
    let mut v = show();
    let mut info = json!({});
    with_http(
        |_| reply(json!({})),
        || assert_eq!(metadata(&mut v, &mut info), Err("分集资料无效")),
    );
    assert_eq!(info, json!({}));
    with_env(
        &[
            ("MYMEDIA_METADATA_URL", "https://metadata.test"),
            ("MYMEDIA_METADATA_TOKEN", "secret"),
        ],
        || {
            with_http(
                |r| match r.url().path() {
                    "/mymedia.metadata.v1.MetadataService/Document" => reply(
                        json!({"resultJson":json!({"eps":5001,"images":{"common":"http://image.test"}}).to_string()}),
                    ),
                    "/mymedia.metadata.v1.MetadataService/Subscription" => {
                        reply(json!({"resultJson":json!({"data":[]}).to_string()}))
                    }
                    _ => panic!("{}", r.url()),
                },
                || {
                    v["automatic"] = json!(false);
                    for offset in [0, 10] {
                        v["feeds"][0]["offset"] = json!(offset);
                        assert!(metadata(&mut v, &mut json!({})).unwrap().is_empty());
                        assert_eq!(v["total"], 0);
                        assert_eq!(v["image"], "");
                    }
                },
            )
        },
    );
}
