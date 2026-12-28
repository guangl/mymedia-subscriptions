use crate::torrent;
use crate::{
    Result, catalog, entries,
    network::{client, fetch, read, text},
    num, releases, rows, s, var,
};
use regex::Regex;
use serde_json::{Value, json};
use std::collections::BTreeSet;
pub mod backup;
pub mod manifest;
pub fn enabled() -> bool {
    var("VIDEO_SEASON_PACKS") == "1"
}

pub fn aliases(show: &Value, doc: &Value, id: i64) -> Vec<String> {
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
pub fn links(garden: &Value, page: &str) -> Vec<(String, String)> {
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
        .filter_map(|r| torrent::magnet(s(&r["magnet"])))
        .collect();
    Regex::new(r#"href="(/torrent/[0-9]{4}/[0-9]{2}/[0-9]{2}/([a-f0-9]{40})\.torrent)""#)
        .unwrap()
        .captures_iter(page)
        .filter(|c| ids.contains(&c[2]))
        .take(4)
        .map(|c| (format!("https://share.xfsub.org{}", &c[1]), c[2].to_owned()))
        .collect()
}
pub fn search(sources: crate::Sources, show: &Value) -> Result<Option<Value>> {
    let Some(id) = s(&show["ref"])
        .strip_prefix("tvmaze:")
        .and_then(|x| x.parse::<i64>().ok())
    else {
        return Ok(None);
    };
    if sources.metadata.is_some() {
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
