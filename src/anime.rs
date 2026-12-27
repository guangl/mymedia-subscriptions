//! Calendar, title localization and periodic episode metadata.
use crate::{
    Result, catalog, merge, model,
    network::{client, lookup, read, remote, text},
    now, num, rows, s, var,
};
use chrono::{Duration, Utc};
use ferrous_opencc::{OpenCC, config::BuiltinConfig};
use regex::Regex;
use scraper::{Html, Selector};
use serde_json::{Value, json};
use std::{
    collections::BTreeMap,
    sync::{LazyLock, Mutex},
};

fn parse_week(page: &str) -> Vec<Value> {
    let html = Html::parse_document(page);
    let mut day = 0;
    let mut list = vec![];
    let link = Selector::parse("a[href^='/anime/']").unwrap();
    let name = Selector::parse("h3[title]").unwrap();
    let cover = Selector::parse("img[src^='https://r2.anibt.net/']").unwrap();
    let rating = Selector::parse(".anibt-poster-rating[title]").unwrap();
    let episode = Regex::new(r"^第(\d+)集$").unwrap();
    let status = Regex::new(r"^(?:[\d,]+ 条资源|待播出|暂无种子|播出中)$").unwrap();
    let clock = Regex::new(r"^(?:[01]\d|2[0-3]):[0-5]\d$").unwrap();
    for node in html.select(&Selector::parse("h2, .anibt-weekly-slot").unwrap()) {
        if node.value().name() == "h2" {
            day = node
                .text()
                .find_map(|t| t.trim().strip_prefix('周')?.chars().next())
                .and_then(|c| "一二三四五六日".chars().position(|d| d == c))
                .map_or(0, |i| i + 1);
            continue;
        }
        let Some(id) = node
            .select(&link)
            .find_map(|a| a.attr("href")?.strip_prefix("/anime/")?.parse::<i64>().ok())
        else {
            continue;
        };
        let Some(title) = node.select(&name).find_map(|a| a.attr("title")) else {
            continue;
        };
        if day == 0 || id <= 0 || title.is_empty() {
            continue;
        }
        let mut v = json!({"bgm":id,"title":title,"day":day,"kind":"anime","feeds":[{"url":model::feed(id),"offset":0}]});
        if let Some(src) = node.select(&cover).find_map(|a| a.attr("src")) {
            v["image"] = json!(src)
        }
        if let Some(score) = node
            .select(&rating)
            .find_map(|a| a.attr("title")?.strip_prefix("评分 ")?.parse::<f64>().ok())
            && (0.0..=10.0).contains(&score)
        {
            v["rating"] = json!(score)
        }
        for t in node.text().map(str::trim) {
            if let Some(c) = episode.captures(t) {
                v["episode"] = json!(c[1].parse::<u32>().ok())
            }
            if status.is_match(t) {
                v["resourceStatus"] = json!(t)
            }
            if clock.is_match(t) {
                v["airTime"] = json!(t)
            }
        }
        list.push(v)
    }
    list
}
static CACHE: Mutex<(i64, Vec<Value>)> = Mutex::new((0, Vec::new()));
fn weekly() -> Vec<Value> {
    let mut cache = CACHE.lock().unwrap();
    if now() - cache.0 >= 300 {
        let items = text(client().get("https://anibt.net/"))
            .map(|html| parse_week(&html))
            .unwrap_or_default();
        if !items.is_empty() {
            *cache = (now(), items)
        }
    }
    if (cache.0 + 28800) / 86400 == (now() + 28800) / 86400 {
        cache.1.clone()
    } else {
        vec![]
    }
}
pub fn calendar(current: i64, season: &Value) -> Result<Vec<Value>> {
    let mut slots = weekly();
    let catalogue = catalog::anime("", &json!(current));
    if !season.is_null() {
        let mut items = catalogue?;
        for row in &mut items {
            if let Some(slot) = slots
                .iter()
                .find(|slot| slot["bgm"] == row["bgm"] && slot["episode"].is_number())
            {
                row["episode"] = slot["episode"].clone()
            }
        }
        return Ok(items);
    }
    if slots.is_empty() {
        slots = catalog::bangumi("")?;
    }
    let catalogue = catalogue.unwrap_or_default();
    for slot in &mut slots {
        let mut item = catalogue
            .iter()
            .find(|r| r["bgm"] == slot["bgm"])
            .cloned()
            .unwrap_or_else(|| json!({"total":0}));
        let poster = if s(&item["image"]).starts_with("https://r2.anibt.net/") {
            item["image"].clone()
        } else {
            json!(catalog::first(&[&slot["poster"], &slot["image"]]))
        };
        merge(&mut item, slot.take());
        item["poster"] = poster;
        *slot = item;
    }
    Ok(slots)
}

fn chinese(t: &str) -> bool {
    static HAN: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"\p{Han}").unwrap());
    static KANA: LazyLock<Regex> =
        LazyLock::new(|| Regex::new(r"[\p{Katakana}\p{Hiragana}]").unwrap());
    HAN.is_match(t) && !KANA.is_match(t)
}
pub fn localize(items: &mut [Value]) {
    static CC: LazyLock<OpenCC> =
        LazyLock::new(|| OpenCC::from_config(BuiltinConfig::T2s).expect("embedded T2S"));
    let separator = Regex::new(r"\s+[/／]\s+").unwrap();
    let mut pending: BTreeMap<String, Vec<usize>> = BTreeMap::new();
    let fallback: Value = serde_json::from_str(include_str!("titles.json")).unwrap();
    for (i, row) in items.iter_mut().enumerate() {
        let raw = s(&row["title"]).to_owned();
        let parts = separator.split(&raw).collect::<Vec<_>>();
        if s(&row["originalTitle"]).is_empty() {
            row["originalTitle"] = json!(parts.last())
        }
        if let Some(t) = parts.iter().find(|t| chinese(t)) {
            row["title"] = json!(CC.convert(t.trim()));
        } else if let Some(name) = fallback[row["bgm"].to_string()].as_str() {
            row["title"] = json!(name)
        } else if (1..500).contains(&raw.chars().count()) {
            row["title"] = json!(parts[0]);
            pending.entry(raw).or_default().push(i)
        }
    }
    let url = var("MYMEDIA_TRANSLATION_URL");
    let token = var("MYMEDIA_TRANSLATION_TOKEN");
    if url.is_empty() || token.is_empty() {
        return;
    }
    let names = pending.keys().collect::<Vec<_>>();
    for batch in names.chunks(24) {
        let Ok(v)=read(client().post(format!("{}/translate",url.trim_end_matches('/'))).bearer_auth(&token).json(&json!({"target_language":"zh-CN","texts":batch,"fields":vec!["title";batch.len()]})))else{break};
        let translations = rows(&v["translations"]);
        if translations.len() != batch.len() {
            break;
        }
        for (name, text) in batch.iter().zip(translations) {
            let t = s(text).trim();
            if chinese(t) && t.chars().count() < 200 {
                for &i in &pending[*name] {
                    items[i]["title"] = json!(CC.convert(t))
                }
            }
        }
    }
}
fn subject(id: i64) -> Result<Value> {
    if var("MYMEDIA_METADATA_URL").is_empty() {
        read(client().get(format!("https://api.bgm.tv/v0/subjects/{id}")))
    } else {
        remote(
            "work/document",
            &json!({"provider":"bangumi","movie":false,"language":"zh-CN","operation":{"work":{"id":id.to_string(),"basic":true}}}),
        )
    }
}
pub fn metadata(show: &mut Value, info: &mut Value) -> Result<Vec<Value>> {
    let id = num(&show["bgm"]);
    if id <= 0 || now() - num(&info["metadata"]) < 43200 {
        return Ok(vec![]);
    }
    let offset = num(&show["feeds"][0]["offset"]);
    if show["automatic"] == true && show["renew"] != true && num(&show["total"]) > 0 {
        return Ok(vec![]);
    }
    let doc = subject(id)?;
    let eps = lookup(
        json!({"op":"bangumi_episodes","id":id}),
        client().get(format!(
            "https://api.bgm.tv/v0/episodes?subject_id={id}&type=0&limit=100"
        )),
    )?;
    if !eps["data"].is_array() {
        return Err("分集资料无效");
    }
    let today = (Utc::now() + Duration::hours(8)).date_naive();
    let aired = rows(&eps["data"])
        .iter()
        .filter_map(|x| {
            let n = x["sort"].as_f64()?;
            (n.fract() == 0.0
                && (1.0..=5000.0).contains(&n)
                && chrono::NaiveDate::parse_from_str(s(&x["airdate"]), "%Y-%m-%d").ok()? <= today)
                .then_some(n as i64)
        })
        .collect::<Vec<_>>();
    if num(&show["total"]) == 0 && offset == 0 && (1..=5000).contains(&num(&doc["eps"])) {
        show["total"] = json!(num(&doc["eps"]))
    }
    if s(&show["image"]).is_empty() && s(&doc["images"]["common"]).starts_with("https://") {
        show["image"] = doc["images"]["common"].clone()
    }
    let mut next = vec![];
    if show["renew"] == true {
        let related = lookup(
            json!({"op":"bangumi_related","id":id}),
            client().get(format!("https://api.bgm.tv/v0/subjects/{id}/subjects")),
        )?;
        for item in rows(&related)
            .iter()
            .filter(|r| r["relation"] == "续集" && r["type"] == 2)
            .take(10)
        {
            let bgm = num(&item["id"]);
            if bgm <= 0 || bgm == id {
                continue;
            }
            let sequel = subject(bgm)?;
            if sequel["platform"] != "TV" {
                continue;
            }
            let mut v = show.clone();
            merge(
                &mut v,
                json!({"season":num(&show["season"])+1,"bgm":bgm,"updated":0,"image":s(&sequel["images"]["common"]),"feeds":[{"url":model::feed(bgm),"offset":0}],"start":1,"end":0,"total":0,"day":0,"locked":[],"corrections":{},"skip":[],"renew":false,"upgrade":false}),
            );
            if model::validate(&v).is_ok() {
                next.push(v)
            }
        }
    }
    merge(info, json!({"metadata":now(),"aired":aired}));
    Ok(next)
}

#[cfg(test)]
#[path = "anime/tests.rs"]
mod tests;
