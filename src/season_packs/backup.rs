//! The public index supplies only a candidate hash. Fetch independently and
//! check the complete manifest before offering an alternative to qBittorrent.
use super::{aliases, manifest};
use crate::{
    Result, catalog, downloads, entries,
    network::{client, fetch, read, text},
    num, releases, rows, s, var,
};
use regex::Regex;
use reqwest::Url;
use scraper::{Html, Selector};
use serde_json::{Value, json};
use std::collections::BTreeSet;

fn candidates(page: &str, alias: &str, season: i64, mut excluded: BTreeSet<String>) -> Vec<String> {
    let dom = Html::parse_document(page);
    let tr = Selector::parse("tr").unwrap();
    let cells = Selector::parse("td").unwrap();
    let link = Selector::parse(r#"a[title][href^="magnet:"]"#).unwrap();
    let number =
        Regex::new(r"(?i)(?:^|[ ._-])s(?:eason)?[ ._-]*([0-9]{1,3})(?:$|[^a-z0-9])").unwrap();
    dom.select(&tr)
        .take(110)
        .filter_map(|row| {
            let element = row.select(&link).next()?;
            let name = element.attr("title")?;
            let tag = number.captures(name)?;
            if tag[1].parse::<i64>().ok()? != season
                || !catalog::terms(&name[..tag.get(0)?.start()])
                    .eq_ignore_ascii_case(&catalog::terms(alias))
            {
                return None;
            }
            let mut cols = row.select(&cells);
            cols.find(|c| c.attr("title").is_some_and(|v| v.ends_with(" Bytes")))?;
            let seeds = cols
                .nth(1)?
                .text()
                .collect::<String>()
                .trim()
                .parse::<u32>()
                .ok()?;
            let hash = downloads::magnet(element.attr("href")?)?;
            (seeds > 0 && excluded.insert(hash.clone())).then_some(hash)
        })
        .take(3)
        .collect()
}

pub fn replacement(show: &Value, st: &Value, key: &str, tasks: &[Value]) -> Result<Option<Value>> {
    let Some(id) = s(&show["ref"])
        .strip_prefix("tvmaze:")
        .and_then(|x| x.parse::<i64>().ok())
    else {
        return Ok(None);
    };
    if !super::enabled()
        || !var("MYMEDIA_METADATA_URL").is_empty()
        || !rows(&show["skip"]).is_empty()
        || !rows(&st["status"][key]["aired"])
            .iter()
            .map(num)
            .eq(1..=num(&show["total"]))
    {
        return Ok(None);
    }
    let missing: Vec<_> = (1..=num(&show["total"]))
        .filter(|n| st["history"][key][n.to_string()].is_null())
        .collect();
    let Some(&first) = missing.first() else {
        return Ok(None);
    };
    let doc = read(client().get(format!("https://api.tvmaze.com/shows/{id}?embed=akas")))?;
    let names = aliases(show, &doc, id);
    let plain = Regex::new(r"^[A-Za-z][A-Za-z0-9 ' -]{3,78}$").unwrap();
    let Some((alias, query)) = names.iter().find_map(|name| {
        let q = name.trim_start_matches(|c: char| c.is_ascii_digit() || ". :_-".contains(c));
        plain.is_match(q).then_some((name, q))
    }) else {
        return Ok(None);
    };
    let mut url = Url::parse("https://knaben.org/search").unwrap();
    url.path_segments_mut()
        .unwrap()
        .extend([query, "0", "1", "seeders"]);
    let page = text(client().get(url))?;
    let excluded = rows(&show["_exclude"])
        .iter()
        .map(s)
        .chain(tasks.iter().map(|t| s(&t["hash"])))
        .chain(entries(&st["jobs"]).map(|(_, j)| s(&j["_expected"])))
        .map(str::to_ascii_lowercase)
        .collect();
    for hash in candidates(&page, alias, num(&show["season"]), excluded) {
        let url = format!(
            "https://itorrents.net/torrent/{}.torrent",
            hash.to_ascii_uppercase()
        );
        let Ok(data) = fetch(&url) else { continue };
        let Some(pack) = manifest::parse(&data, &hash, show, &names) else {
            continue;
        };
        let mut row = json!({"n":first,"url":url,"score":releases::rank(s(&pack["root"])),"_pack":pack,"_episodes":missing});
        let count = missing.len();
        let label = if count == 1 {
            format!("第 {first} 集")
        } else if count as i64 == num(&show["total"]) {
            format!("全 {count} 集")
        } else {
            format!("补 {count} 集")
        };
        row["title"] = json!(format!(
            "{} · 第 {} 季{label} · Knaben",
            s(&show["title"]),
            show["season"]
        ));
        let groups = super::groups(show, &pack)?;
        let size: i64 = missing
            .iter()
            .flat_map(|n| &groups[n])
            .map(|name| num(&pack["sizes"][name]))
            .sum();
        row["size"] = json!(size);
        if count as i64 != num(&show["total"]) {
            row["_selectFeature"] =
                crate::project(show, &["kind", "season", "total", "title", "ref"]);
        }
        return Ok(Some(row));
    }
    Ok(None)
}

#[cfg(test)]
#[path = "../../tests/unit/season_packs/backup/tests.rs"]
mod tests;
