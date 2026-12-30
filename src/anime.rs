//! Calendar, title localization and periodic episode metadata.
use crate::{
    Result, catalog, merge, model,
    network::{client, read, text},
    num, rows, s,
};
use chrono::{Duration, Utc};
use ferrous_opencc::{OpenCC, config::BuiltinConfig};
use regex::Regex;
use scraper::{Html, Selector};
use serde_json::{Value, json};
use std::{collections::BTreeMap, sync::LazyLock, time::Duration as Timeout};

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
pub fn weekly() -> Vec<Value> {
    text(client().get("https://anibt.net/"))
        .map(|html| parse_week(&html))
        .unwrap_or_default()
}
pub fn calendar(
    sources: crate::Sources,
    current: i64,
    season: &Value,
    mut slots: Vec<Value>,
) -> Result<Vec<Value>> {
    let catalogue = catalog::anime(sources, "", &json!(current));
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
        slots = catalog::bangumi(sources, "")?;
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
pub fn localize(sources: crate::Sources, items: &mut [Value]) {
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
    let Some(translate) = sources.translate else {
        return;
    };
    let names = pending.keys().collect::<Vec<_>>();
    for batch in names.chunks(24) {
        let Ok(v) = translate(batch) else { break };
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
pub(crate) fn subject(sources: crate::Sources, id: i64) -> Result<Value> {
    if let Some(remote) = sources.metadata {
        remote(
            "document",
            &json!({"provider":"bangumi","movie":false,"language":"zh-CN","operation":{"work":{"id":id.to_string(),"basic":true}}}),
        )
    } else {
        read(client().get(format!("https://api.bgm.tv/v0/subjects/{id}")))
    }
}
fn episode_list(sources: crate::Sources, id: i64) -> Result<Value> {
    let result = sources.lookup(
        json!({"op":"bangumi_episodes","id":id}),
        client()
            .get(format!(
                "https://api.bgm.tv/v0/episodes?subject_id={id}&type=0&limit=100"
            ))
            .timeout(Timeout::from_secs(5)),
    );
    // Keep configured metadata requests on their gateway. For direct access,
    // the alternate subject endpoint also includes specials.
    if sources.metadata.is_some() || result.is_ok() {
        return result;
    }
    let mut doc = read(client().get(format!("https://api.bgm.tv/subject/{id}/ep")))?;
    if doc["id"] != id {
        return Err("分集资料不匹配");
    }
    Ok(json!({"data":doc["eps"].take()}))
}

/// One response from the catalogue. Scheduling and renewal are host decisions.
#[derive(serde::Serialize, serde::Deserialize)]
pub struct EpisodeData {
    pub episode_count: i64,
    /// Inclusive absolute range, only for a complete, consecutive regular episode list.
    pub numbering: Option<(i64, i64)>,
    pub image: String,
    pub aired: Vec<i64>,
    pub sequels: Vec<(i64, String)>,
}

pub fn episodes(sources: crate::Sources, id: i64, include_sequels: bool) -> Result<EpisodeData> {
    let doc = subject(sources, id)?;
    if doc.get("id").is_some() && doc["id"] != id {
        return Err("番剧资料不匹配");
    }
    let eps = episode_list(sources, id)?;
    let list = eps["data"].as_array().ok_or("分集资料无效")?;
    let count = doc["eps"].as_i64().unwrap_or_default();
    // total_episodes includes specials. Only use an exact AniBT match to fill
    // a missing declared count, never the number of episodes published so far.
    let episode_count = if count == 0 {
        catalog::anime(sources, &format!("bgm:{id}"), &Value::Null)
            .unwrap_or_default()
            .iter()
            .find(|row| row["bgm"] == id)
            .map_or(0, |row| num(&row["total"]))
    } else {
        count
    };
    let today = (Utc::now() + Duration::hours(8)).date_naive();
    let mut numbers = Vec::new();
    let mut aired = Vec::new();
    for row in list {
        if row.get("subject_id").is_some() && row["subject_id"] != id {
            return Err("分集资料不匹配");
        }
        if row.get("type").is_some() && row["type"] != 0 {
            continue;
        }
        let n = row["sort"].as_f64().unwrap_or_default();
        if n.fract() != 0.0 || !(1.0..=5000.0).contains(&n) {
            numbers.push(0);
            continue;
        }
        numbers.push(n as i64);
        if chrono::NaiveDate::parse_from_str(s(&row["airdate"]), "%Y-%m-%d")
            .is_ok_and(|date| date <= today)
        {
            aired.push(n as i64);
        }
    }
    numbers.sort_unstable();
    let numbering = match (numbers.first(), numbers.last()) {
        (Some(&first), Some(&last))
            if first > 0
                && numbers.len() as i64 == episode_count
                && numbers.iter().copied().eq(first..=last)
                && eps.get("total").is_none_or(|total| *total == list.len())
                && eps.get("offset").is_none_or(|offset| *offset == 0) =>
        {
            Some((first, last))
        }
        _ => None,
    };
    let mut sequels = Vec::new();
    if include_sequels {
        let related = sources.lookup(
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
            let sequel = subject(sources, bgm)?;
            if sequel["platform"] != "TV" {
                continue;
            }
            sequels.push((bgm, s(&sequel["images"]["common"]).to_owned()));
        }
    }
    Ok(EpisodeData {
        episode_count,
        numbering,
        image: s(&doc["images"]["common"]).to_owned(),
        aired,
        sequels,
    })
}

#[cfg(any(test, feature = "fixtures"))]
#[path = "../tests/unit/anime/tests.rs"]
pub mod tests;
