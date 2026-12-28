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

/// A receipt travels with the published copy, including across container mount
/// aliases. Rename changes ctime, so bind only the stable fingerprint fields.
pub const ORGANIZED_PATH: &str = "user.media-subscriptions-path";

fn stamp(inode: u64, bytes: u64, seconds: i64, nanos: i64) -> String {
    format!("{inode}:{bytes}:{seconds}:{nanos}")
}

pub fn history_key(identity: &Value) -> Option<String> {
    let [inode, bytes, modified] = identity.as_array()?.as_slice() else {
        return None;
    };
    let ns = modified.as_i64()?;
    Some(stamp(
        inode.as_u64()?,
        bytes.as_u64()?,
        ns.div_euclid(1_000_000_000),
        ns.rem_euclid(1_000_000_000),
    ))
}

pub fn path_receipt(relative: &str, inode: u64, bytes: u64, seconds: i64, nanos: i64) -> String {
    format!("{}:{relative}", stamp(inode, bytes, seconds, nanos))
}

pub fn path_key(version: &str) -> Option<&str> {
    let (_, stamp) = version.split_once(':')?;
    let (end, _) = stamp.match_indices(':').nth(3)?;
    Some(&stamp[..end])
}

pub fn delivered(relative: &str, version: &str, receipt: &[u8]) -> bool {
    path_key(version).is_some_and(|key| {
        receipt
            .strip_prefix(key.as_bytes())
            .and_then(|s| s.strip_prefix(b":"))
            == Some(relative.as_bytes())
    })
}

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

pub const EXCLUDED_PROVIDERS: &[&str] = &["av"];
pub const FIRST_KIND: &str = "movie";
pub fn reject_legacy(payload: &Value) -> Option<&'static str> {
    (payload["kind"] == "av"
        || payload["show"]["kind"] == "av"
        || payload.get("avSource").is_some())
    .then_some("旧订阅已保留待迁移，请按电影名称重新搜索")
}
pub fn prepare_movie(movie: &mut Value) -> Option<()> {
    let map = movie.as_object_mut()?;
    let series = map.remove("series").unwrap_or_default();
    let date = map.remove("date").unwrap_or_default();
    if movie["title"].as_str().is_none_or(str::is_empty) {
        movie["title"] = series;
    }
    let year = date
        .as_str()
        .filter(|d| !d.is_empty())
        .or_else(|| movie["year"].as_str())
        .unwrap_or_default();
    movie["year"] = json!(year.chars().take(4).collect::<String>());
    quality_candidate(movie)
}
pub fn preparation_priority(pending: bool, kind: &str) -> (bool, bool) {
    (!pending, kind != "av")
}
pub fn annotate(
    state: &mut Value,
    enabled: bool,
    mut report: impl FnMut(&str, &str, Option<&Downloads>) -> Option<Value>,
) {
    if !enabled || state["preview"] == true || !state.is_object() {
        return;
    }
    state["canPrepare"] = json!(true);
    if state["live"] != true {
        return;
    }
    let active: HashMap<_, _> = state["shows"]
        .as_object()
        .into_iter()
        .flatten()
        .filter(|(_, show)| show["enabled"] == true)
        .map(|(k, s)| (k.clone(), identity(s)))
        .collect();
    let jobs = downloads(&state["jobs"]);
    for item in state["items"].as_array_mut().into_iter().flatten() {
        if let Some(key) = item["id"].as_str()
            && let Some(id) = active.get(key)
            && let Some(value) = report(key, id, jobs.get(key))
        {
            item["preparation"] = value;
        }
    }
}
pub fn preparation(mut result: Value, tracks: &[(u64, &str)]) -> Value {
    match tracks {
        [] => {}
        [(episode, status)] => {
            result["episode"] = json!(episode);
            result["subtitles"] = json!(status);
        }
        _ => {
            result["subtitles"] = json!(
                tracks
                    .iter()
                    .map(|(n, status)| format!("第 {n} 集 · {status}"))
                    .collect::<Vec<_>>()
                    .join("；")
            )
        }
    }
    result
}

pub fn removal_hints(
    mut hints: Value,
    fingerprint: &str,
    tmdb: Option<&str>,
    bangumi: Option<&str>,
) -> Value {
    let prefix = fingerprint
        .match_indices(':')
        .nth(4)
        .map(|(n, _)| &fingerprint[..=n])
        .unwrap_or_default();

    hints["prefix"] = json!(prefix);
    if let Some(id) = tmdb {
        hints["tmdb"] = json!(id)
    }
    if let Some(id) = bangumi {
        hints["bangumi"] = json!(id)
    }
    hints
}

pub fn quality_scope<T: std::ops::BitAnd<Output = T>>(library: T, item: T) -> T {
    library & item
}
