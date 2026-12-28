use super::{localize, parse_week};
use crate::{
    catalog,
    support::{reply, with_env, with_http},
};
use axum::http::Response;
use chrono::{Datelike, Duration, Utc};
use serde_json::{Value, json};

#[cfg_attr(test, test)]
pub fn weekly_slots_keep_original_names_and_specific_episodes() {
    let mut items = parse_week(
        r#"<h2>周三</h2><div class="anibt-weekly-slot"><time>20:01</time><a href="/anime/42"><h3 title="動畫 / アニメ"></h3></a><span>第12集</span><span>播出中</span></div>"#,
    );
    localize(crate::Sources::default(), &mut items);
    assert_eq!(items[0]["title"], "动画");
    assert_eq!(items[0]["originalTitle"], "アニメ");
    assert_eq!(items[0]["day"], 3);
    assert_eq!(items[0]["episode"], 12);
    assert_eq!(items[0]["airTime"], "20:01");
}
#[cfg_attr(test, test)]
pub fn weekly_slots_reject_invalid_ids_days_and_ratings() {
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

#[cfg_attr(test, test)]
pub fn calendar_uses_current_response_without_reusing_previous_requests() {
    let now = Utc::now() + Duration::hours(8);
    let current = i64::from(now.year()) * 4 + i64::from(now.month0() / 3);
    let mut attempts = 0;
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
                    3 => {
                        r#"<h2>周二</h2><div class="anibt-weekly-slot"><a href="/anime/2"><h3 title="二"></h3></a><span>第4集</span></div>"#
                    }
                    _ => panic!("no weekly lookup for a different season"),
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
            let fallback = catalog::discover(crate::Sources::default(), &weekly).unwrap();
            assert_eq!(fallback[0]["poster"], "https://img.test/4");
            let rows = catalog::discover(crate::Sources::default(), &weekly).unwrap();
            assert_eq!(rows[0]["poster"], "https://r2.anibt.net/1.png");
            assert_eq!(rows[1]["total"], 12);
            assert_eq!(rows[2]["total"], 0);
            let season = catalog::discover(
                crate::Sources::default(),
                &json!({"kind":"anime","season":current}),
            )
            .unwrap();
            assert!(season[0].get("episode").is_none());
            assert_eq!(season[1]["episode"], 4);
            assert_eq!(season[2]["bgm"], 5);
            let following = catalog::discover(
                crate::Sources::default(),
                &json!({"kind":"anime","season":current+1}),
            )
            .unwrap();
            assert!(following[1].get("episode").is_none());
        },
    );
}

const TRANSLATION: &[(&str, &str)] = &[
    ("MYMEDIA_TRANSLATION_URL", "https://translation.test/"),
    ("MYMEDIA_TRANSLATION_TOKEN", "secret"),
];
pub fn localization_deduplicates_and_validates_translations(sources: fn() -> crate::Sources) {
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
            || localize(sources(), &mut rows),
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
pub fn localization_preserves_first_title_on_missing_config_or_failed_batch(
    sources: fn() -> crate::Sources,
) {
    let mut rows = [json!({"title":"Alpha ／ Beta"})];
    with_env(&TRANSLATION[..1], || localize(sources(), &mut rows));
    with_env(TRANSLATION, || {
        with_http(
            |_| reply(json!({"translations":["甲","乙"]})),
            || localize(sources(), &mut rows),
        );
        with_http(|_| Err("offline"), || localize(sources(), &mut rows));
    });
    assert_eq!(rows[0], json!({"title":"Alpha","originalTitle":"Beta"}));
}
