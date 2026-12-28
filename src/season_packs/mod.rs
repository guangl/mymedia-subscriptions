//! A full season is one transfer. The file list, not the release title,
//! must account for every aired episode before a transfer may be reserved.
use crate::{
    Result, catalog, downloads, entries,
    network::{client, fetch, read, text},
    num, releases, rows, s, var,
};
use manifest::INVALID;
use regex::Regex;
use serde_json::{Value, json};
use std::{
    collections::BTreeSet,
    path::{Path, PathBuf},
};

pub(crate) use backup::replacement;

mod backup;
mod manifest;
#[cfg(test)]
#[path = "../../tests/unit/season_packs/tests.rs"]
pub(crate) mod tests;

pub fn enabled() -> bool {
    var("VIDEO_SEASON_PACKS") == "1"
}

fn aliases(show: &Value, doc: &Value, id: i64) -> Vec<String> {
    if doc["id"] != id
        || doc["language"] != "Japanese"
        || num(&show["year"]) == 0
        || !s(&doc["premiered"]).starts_with(&format!("{}-", show["year"]))
        || !["title", "originalTitle"].iter().any(|k| {
            catalog::terms(s(&show[*k])).eq_ignore_ascii_case(&catalog::terms(s(&doc["name"])))
        })
    {
        return vec![];
    }
    let reject = Regex::new(r"(?i)season|第.{1,4}季|://|magnet:|[[:cntrl:]]").unwrap();
    std::iter::once(s(&doc["name"]))
        .chain(
            rows(&doc["_embedded"]["akas"])
                .iter()
                .filter(|x| x["country"].is_null() || x["country"]["code"] == "JP")
                .map(|x| s(&x["name"])),
        )
        .filter(|x| {
            x.chars().count() <= 120 && x.chars().any(char::is_alphabetic) && !reject.is_match(x)
        })
        .take(12)
        .map(str::to_owned)
        .collect()
}
fn links(garden: &Value, page: &str) -> Vec<(String, String)> {
    let ids: BTreeSet<_> = rows(&garden["resources"])
        .iter()
        .take(100)
        .filter(|r| {
            let title = s(&r["title"]);
            r["type"] == "日剧"
                && (title.contains("合集") || title.contains("全集"))
                && !["特別篇", "特别篇", "剧场版"]
                    .iter()
                    .any(|q| title.contains(q))
        })
        .filter_map(|r| downloads::magnet(s(&r["magnet"])))
        .collect();
    Regex::new(r#"href="(/torrent/[0-9]{4}/[0-9]{2}/[0-9]{2}/([a-f0-9]{40})\.torrent)""#)
        .unwrap()
        .captures_iter(page)
        .filter(|c| ids.contains(&c[2]))
        .take(4)
        .map(|c| (format!("https://share.xfsub.org{}", &c[1]), c[2].to_owned()))
        .collect()
}
pub fn search(show: &Value) -> Result<Option<Value>> {
    let Some(id) = s(&show["ref"])
        .strip_prefix("tvmaze:")
        .and_then(|x| x.parse::<i64>().ok())
    else {
        return Ok(None);
    };
    if !var("MYMEDIA_METADATA_URL").is_empty() {
        return Ok(None);
    }
    let doc = read(client().get(format!("https://api.tvmaze.com/shows/{id}?embed=akas")))?;
    let names = aliases(show, &doc, id);
    let jp = Regex::new("[一-龯ぁ-ヶ]").unwrap();
    let Some(query) = names.iter().find(|name| jp.is_match(name)) else {
        return Ok(None);
    };
    let garden = read(
        client()
            .get("https://api.animes.garden/resources")
            .query(&[("search", query)]),
    )?;
    let page = text(
        client()
            .get("https://share.xfsub.org/search.php")
            .query(&[("keyword", query)]),
    )?;
    let mut failed = false;
    for (url, hash) in links(&garden, &page) {
        let Ok(data) = fetch(&url) else {
            failed = true;
            continue;
        };
        if let Some(pack) = manifest::parse(&data, &hash, show, &names) {
            let size = entries(&pack["sizes"]).map(|(_, x)| num(x)).sum::<i64>();
            let title = format!(
                "{} · 第 {} 季全 {} 集 · 旋风动漫 / Anime Garden",
                s(&show["title"]),
                show["season"],
                show["total"]
            );
            return Ok(Some(
                json!({"title":title,"n":1,"reason":"","score":releases::rank(s(&pack["root"])),"url":url,"size":size,"_episodes":(1..=num(&show["total"])).collect::<Vec<_>>(),"_pack":pack}),
            ));
        }
    }
    if failed {
        return Err("整季种子暂时无法获取");
    }
    Ok(None)
}

pub fn check_submission(row: &Value, hash: &str) -> Result<()> {
    if !row["_pack"].is_object() {
        return Ok(());
    }
    if row["_pack"]["digest"] != hash {
        return Err(INVALID);
    }
    for k in ["series", "stage"] {
        check_space(
            &crate::delivery::root(k)?,
            row["size"].as_u64().ok_or(INVALID)?,
        )?;
    }
    Ok(())
}

fn check_space(root: &Path, size: u64) -> Result<()> {
    let d = rustix::fs::statvfs(root).map_err(|_| "无法核对整季下载空间")?;
    let reserve = var("MIN_GIB")
        .parse::<u64>()
        .unwrap_or(5)
        .saturating_mul(1 << 30);
    if d.f_bavail.saturating_mul(d.f_frsize) < reserve.saturating_add(size.saturating_mul(2)) {
        return Err("整季下载及入库空间不足");
    }
    Ok(())
}

pub fn select(show: &Value, j: &Value, base: &Path, paths: &mut Vec<PathBuf>) -> Result<()> {
    manifest::verify(show, j)?;
    let pack = &j["_pack"];
    let dir = base.join(s(&pack["root"]));
    let sizes = pack["sizes"].as_object().ok_or(INVALID)?;
    if paths.len() != sizes.len() {
        return Err(INVALID);
    }
    let mut selected = None;
    let mut found = BTreeSet::new();
    let mut target = show.clone();
    target["title"] = pack["alias"].clone();
    target["originalTitle"] = Value::Null;
    for p in paths.iter() {
        let name = p.file_name().and_then(|x| x.to_str()).ok_or(INVALID)?;
        if p.parent() != Some(&dir)
            || sizes.get(name).and_then(Value::as_u64)
                != Some(p.metadata().map_err(|_| INVALID)?.len())
        {
            return Err(INVALID);
        }
        if crate::delivery::video(p) {
            let stem = crate::delivery::stem(p);
            let n = releases::number(&target, &stem).ok_or(INVALID)?;
            if !found.insert(n) {
                return Err(INVALID);
            }
            if n == num(&j["n"]) {
                selected = Some(format!("{stem}."))
            }
        }
    }
    if !found.iter().copied().eq(1..=num(&show["total"])) {
        return Err(INVALID);
    }
    let prefix = selected.ok_or(INVALID)?;
    paths.retain(|p| {
        p.file_name()
            .and_then(|x| x.to_str())
            .is_some_and(|x| x.starts_with(&prefix))
    });
    Ok(())
}
