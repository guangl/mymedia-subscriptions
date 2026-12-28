//! Shared policy for subscription identities and library candidates.
use chrono::{Datelike, NaiveDate};
use regex::Regex;
use serde_json::{Value, json};
use std::{
    collections::{BTreeMap, HashMap},
    sync::LazyLock,
};

pub mod readiness;
#[cfg(test)]
#[path = "../../tests/core/tests.rs"]
mod tests;

pub fn tmdb_hint(title: &str) -> Option<&str> {
    static TAG: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"(?i)\[tmdbid=([0-9]+)\]").unwrap());
    let mut ids = TAG.captures_iter(title).map(|c| c.get(1).unwrap().as_str());
    let first = ids.next()?;
    (first.parse::<u64>().is_ok_and(|n| n > 0) && ids.all(|id| id == first)).then_some(first)
}

pub fn anime_reference(show: &Value) -> Option<String> {
    match show["bgm"].as_u64().unwrap_or_default() {
        0 => Some(format!("tmdb:{}", tmdb_hint(show["title"].as_str()?)?)),
        id => Some(format!("bangumi:{id}")),
    }
}
pub struct Prefetch<'a> {
    pub kind: &'a str,
    pub provider: String,
    pub id: String,
    pub season: u64,
}
pub fn prefetch(show: &Value) -> Option<Prefetch<'_>> {
    let kind = show["kind"].as_str()?;
    let (provider, id) = match kind {
        "anime" => {
            let reference = anime_reference(show)?;
            let (p, id) = reference.split_once(':')?;
            (p.to_owned(), id.to_owned())
        }
        "av" | "movie" | "series" => {
            let (p, id) = show["ref"].as_str()?.split_once(':')?;
            if !matches!(
                (kind, p),
                ("av", "av") | ("movie", "wikidata" | "tmdb") | ("series", "tmdb" | "tvmaze")
            ) {
                return None;
            }
            (p.to_owned(), id.to_owned())
        }
        _ => return None,
    };
    let season = if matches!(kind, "anime" | "series") {
        show["season"].as_u64().unwrap_or(1)
    } else {
        0
    };
    if season > 999 {
        return None;
    }

    Some(Prefetch {
        kind,
        provider,
        id,
        season,
    })
}
pub fn identity(show: &Value) -> String {
    let anime = (show["kind"] == "anime").then(|| anime_reference(show));
    json!([
        show["kind"],
        show["ref"],
        show["bgm"],
        show["season"],
        anime
    ])
    .to_string()
}

// Compact snapshots omit anime episode numbers. Match by transfer tag there,
// and use the full worker snapshot as the only source of episode numbers.
pub type Downloads = BTreeMap<String, Option<u64>>;

pub fn downloads(jobs: &Value) -> HashMap<String, Downloads> {
    let mut result = HashMap::new();
    for (tag, job) in jobs.as_object().into_iter().flatten() {
        if matches!(
            job["state"].as_str(),
            Some("downloading" | "forcedDL" | "下载中")
        ) && job["progress"].as_f64().is_none_or(|p| p < 1.0)
            && let Some(key) = job["key"].as_str()
        {
            result
                .entry(key.to_owned())
                .or_insert_with(Downloads::new)
                .insert(tag.clone(), job["n"].as_u64());
        }
    }
    result
}

pub fn targets(kind: &str, active: Option<&Downloads>) -> BTreeMap<u64, String> {
    active
        .into_iter()
        .flatten()
        .filter_map(|(tag, n)| {
            let episode = match kind {
                "movie" | "av" => 0,
                _ => n.filter(|n| *n > 0)?,
            };
            Some((episode, tag.clone()))
        })
        .collect()
}

pub fn movie(film: &Value) -> Option<Value> {
    let key = film["key"].as_str()?;
    let title = film["title"].as_str()?.trim();
    let year = NaiveDate::parse_from_str(film["date"].as_str()?, "%Y-%m-%d")
        .ok()?
        .year();
    if !positive_id(key.strip_prefix("tmdb:")?)
        || title.is_empty()
        || film["future"] != false
        || !film["versions"].as_array()?.is_empty()
    {
        return None;
    }
    Some(
        json!({"title":title,"year":year,"poster":film["poster"].as_str().unwrap_or_default(),
        "originalTitle":film["originalTitle"].as_str().unwrap_or_default()}),
    )
}

fn positive_id(id: &str) -> bool {
    id.bytes().all(|b| b.is_ascii_digit()) && id.parse::<u64>().is_ok_and(|n| n > 0)
}
pub const VIDEO_KINDS: [&str; 4] = ["movie", "anime", "series", "documentary"];
pub fn quality_candidate(item: &mut Value) -> Option<()> {
    let kind = item["kind"].as_str()?;
    let (provider, id) = item["ref"].as_str()?.split_once(':')?;
    let episode = item["episode"].as_str()?;
    let digits =
        |v: &str, max| !v.is_empty() && v.len() <= max && v.bytes().all(|b| b.is_ascii_digit());
    let eligible = if episode.is_empty() {
        matches!(kind, "movie" | "documentary") && matches!(provider, "tmdb" | "wikidata")
    } else {
        matches!(kind, "series" | "anime" | "documentary")
            && digits(episode, 4)
            && digits(item["season"].as_str()?, 3)
            && (matches!(provider, "tmdb" | "tvmaze") || kind == "anime" && provider == "bangumi")
    };
    if !eligible || id.is_empty() {
        return None;
    }
    static ANIMATION: LazyLock<Regex> =
        LazyLock::new(|| Regex::new("(?i)动画|動畫|アニメ|animation|anime").unwrap());
    let genres = item.as_object_mut()?.remove("genres").unwrap_or_default();
    item["animated"] = Value::Bool(ANIMATION.is_match(genres.as_str().unwrap_or_default()));
    Some(())
}

/// Only the delivery worker's exact backup names prove an upgrade.
pub fn upgrade_backup(name: &str) -> bool {
    static NAME: LazyLock<Regex> =
        LazyLock::new(|| Regex::new(r"^\.quality-upgrade-[0-9a-f]{32}\.(bak|replaced)$").unwrap());
    NAME.is_match(name)
}
pub fn check_upgrade(arrived: bool, problem: &str, missing: bool) -> bool {
    arrived && problem.is_empty() && !missing
}
