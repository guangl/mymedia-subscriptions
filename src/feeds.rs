use crate::{
    Result,
    model::{self, PERSONAL, matches},
    network::{self, client, fetch},
    num, remove, rows, s,
    season_packs::manifest,
};
use base64::{Engine, engine::general_purpose::STANDARD};
use chrono::DateTime;
use regex::Regex;
use reqwest::Url;
use roxmltree::Document;
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::{
    collections::{BTreeMap, BTreeSet},
    num::NonZeroU64,
    sync::{Arc, LazyLock},
};

fn release_url(id: &str) -> Result<String> {
    if !matches(r"^o?rel_[A-Za-z0-9_-]{1,175}$", id) {
        return Err("无效的 AniBT 发布编号");
    }
    Ok(format!(
        "https://anibt.net/api/{}torrent/{id}.torrent",
        if id.starts_with('o') { "other-" } else { "" }
    ))
}
pub fn torrent(input: &str) -> Result<Value> {
    let (name, bytes) = if input.starts_with("magnet:?") {
        let err = "无效磁力链接";
        let url = Url::parse(input).map_err(|_| err)?;
        let xt: Vec<_> = url
            .query_pairs()
            .filter(|(k, _)| k == "xt")
            .map(|(_, v)| v.into_owned())
            .collect();
        if input.len() > 8192
            || !(1..=2).contains(&xt.len())
            || xt.iter().any(|x| {
                !matches(
                    r"(?i)^urn:(?:btih:(?:[a-f0-9]{40}|[a-z2-7]{32})|btmh:1220[a-f0-9]{64})$",
                    x,
                )
            })
        {
            return Err(err);
        }
        let req = || {
            client()
                .post("https://anibt.net/api/magnet-to-torrent")
                .json(&json!({"magnet":format!("magnet:?xt={}",xt.join("&xt="))}))
        };
        ("magnet".to_string(), network::bytes(req())?)
    } else {
        let id=Regex::new(r"^https://anibt\.net/(?:api/(?:other-)?torrent/|(?:other-)?release/)(o?rel_[a-zA-Z0-9_-]{1,175})(?:\.torrent)?$").unwrap().captures(input).map(|c|c[1].to_string()).unwrap_or_else(||input.into());
        let bytes = fetch(&release_url(&id)?)?;
        (id, bytes)
    };
    if !bytes.starts_with(b"d") || !bytes.ends_with(b"e") {
        return Err("种子文件无效");
    }
    Ok(json!({"name":format!("{name}.torrent"),"content":STANDARD.encode(bytes)}))
}
pub fn episode(title: &str) -> i64 {
    for pattern in [
        r"(?i)S\d+E(\d+)",
        r"第\s*(\d+)\s*[话話集]",
        r"(?i)(?:\[|【| - |\bEP\s*)(\d{1,4})(?:v\d+)?(?:\s|\]|】|$)",
    ] {
        if let Some(n) = Regex::new(pattern)
            .unwrap()
            .captures(title)
            .and_then(|c| c[1].parse().ok())
            && !matches!(n, 720 | 1080 | 2160)
        {
            return n;
        }
    }
    0
}
pub fn parse(data: &[u8]) -> Result<Vec<Value>> {
    let err = "需要 RSS 2.0";
    let doc = Document::parse(std::str::from_utf8(data).map_err(|_| err)?).map_err(|_| err)?;
    let channel = doc
        .root_element()
        .children()
        .find(|x| x.has_tag_name("channel"))
        .ok_or(err)?;
    let mut output = vec![];
    for item in channel
        .children()
        .filter(|n| n.has_tag_name("item"))
        .take(500)
    {
        let node = |name: &str| {
            item.children()
                .find(|x| x.is_element() && x.tag_name().name() == name)
        };
        let field = |name: &str| node(name).and_then(|x| x.text()).unwrap_or("");
        let title = field("title").chars().take(512).collect::<String>();
        let enclosure = node("enclosure");
        let mut url = [
            field("torrentUrl"),
            field("magnetURI"),
            enclosure.and_then(|x| x.attribute("url")).unwrap_or(""),
            field("link"),
        ]
        .into_iter()
        .find(|x| !x.is_empty())
        .unwrap_or("")
        .to_string();
        if node("releaseId")
            .is_some_and(|x| x.tag_name().namespace() == Some("https://anibt.net/xmlns/rss/1.0/"))
            && let Ok(url2) = release_url(field("releaseId"))
        {
            url = url2
        }
        let size = field("fileSize")
            .parse::<i64>()
            .ok()
            .or_else(|| enclosure?.attribute("length")?.parse().ok())
            .unwrap_or_default();
        let ep = if field("episode").is_empty() {
            episode(&title)
        } else {
            field("episode").parse().unwrap_or_default()
        };
        let bgm = if matches!(field("type"), "" | "anime") {
            field("bgmId").parse::<i64>().unwrap_or(0)
        } else {
            0
        };
        let mut release = json!({"published":DateTime::parse_from_rfc2822(field("pubDate")).map(|x|x.timestamp()).unwrap_or(0),"title":title,"url":url,"group":field("groupName"),"subtitle":field("subtitle"),"resolution":field("resolution"),"version":field("version"),"ep":ep,"bgm":bgm,"animeTitle":field("animeTitle"),"size":size});
        if field("episodeKey").contains('-') {
            release["episodeRange"] = json!(field("episodeKey"));
        }
        if release["episodeRange"].is_null()
            && s(&release["url"]).starts_with("https://mikanani.me/Download/")
        {
            static RANGE: LazyLock<Regex> = LazyLock::new(|| {
                Regex::new(r"(?i)(?:\[|【|\s)([0-9]{1,3})\s*[-~～]\s*([0-9]{1,3})(?:\s*(?:END|FIN|全集|合集))?(?:\]|】|\s|$)").unwrap()
            });
            static SEASON: LazyLock<Regex> =
                LazyLock::new(|| Regex::new(r"(?i)\bs(?:eason)?\s*$").unwrap());
            let title = s(&release["title"]);
            if let Some(c) = RANGE
                .captures_iter(title)
                .find(|c| !SEASON.is_match(&title[..c.get(1).unwrap().start()]))
            {
                let start = c[1].parse::<i64>().unwrap_or(0);
                let end = c[2].parse::<i64>().unwrap_or(0);
                if start > 0 && end > start && end - start < 100 {
                    release["episodeRange"] = json!(format!("{start}-{end}"));
                    release["ep"] = json!(start);
                }
            }
        }
        output.push(release)
    }
    Ok(output)
}
/// Resolve an AniBT range before a single-episode quality comparison.
/// A missing result means the pack cannot be safely mapped to this episode.
pub fn quality_episode(release: Value, season: i64, target: i64) -> Result<Option<Value>> {
    quality_episode_with(release, season, target, network::manifest)
}

pub fn quality_episode_with(
    mut release: Value,
    season: i64,
    target: i64,
    load: impl FnOnce(&str) -> Result<Arc<[u8]>>,
) -> Result<Option<Value>> {
    static PACK: LazyLock<Regex> = LazyLock::new(|| {
        Regex::new(
            r"(?i)合集|全集|\b(?:batch|complete|pack)\b|\[[0-9]{1,4}\s*[-~～]\s*[0-9]{1,4}\b",
        )
        .unwrap()
    });
    let range = s(&release["episodeRange"]);
    if range.is_empty() {
        return Ok((!PACK.is_match(s(&release["title"]))).then_some(release));
    }
    let Some((first, last)) = range
        .split_once('-')
        .and_then(|(a, b)| Some((a.parse().ok()?, b.parse().ok()?)))
    else {
        return Ok(None);
    };
    let url = s(&release["url"]);
    let mikan = matches(
        r"^https://mikanani\.me/Download/[0-9]+/[a-fA-F0-9]{40}\.torrent$",
        url,
    );
    if first != num(&release["ep"])
        || !(first..=last).contains(&target)
        || !mikan
            && !matches(
                r"^https://anibt\.net/api/(?:other-)?torrent/o?rel_[a-zA-Z0-9_-]{1,175}\.torrent$",
                url,
            )
    {
        return Ok(None);
    }
    let Some(file) = manifest::anime_episode(&load(url)?, season, first, last, target) else {
        return Ok(None);
    };
    if mikan
        && !url
            .to_ascii_lowercase()
            .ends_with(&format!("/{}.torrent", s(&file["digest"])))
    {
        return Ok(None);
    }
    release["size"] = file["size"].clone();
    release["episodeFile"] = file;
    Ok(Some(release))
}

pub fn credentials(link: &str) -> Result<Value> {
    let err = "请粘贴 AniBT「我的订阅」生成的完整个人 RSS 链接";
    let u = Url::parse(link.trim()).map_err(|_| err)?;
    if u.as_str().split('?').next() != Some(PERSONAL) || u.fragment().is_some() {
        return Err(err);
    }
    let mut key = None;
    let mut limit = None;
    for (k, v) in u.query_pairs() {
        match k.as_ref() {
            "key" | "token"
                if key.is_none()
                    && (1..=1024).contains(&v.len())
                    && v.bytes().all(|c| c.is_ascii_graphic()) =>
            {
                key = Some(v.into_owned())
            }
            "limit" if limit.is_none() => {
                limit = Some(
                    v.parse::<u32>()
                        .ok()
                        .filter(|n| (1..=200).contains(n))
                        .ok_or(err)?,
                )
            }
            _ => return Err(err),
        }
    }
    Ok(json!({"key":key.ok_or(err)?,"limit":limit.unwrap_or(50)}))
}
pub fn personal(params: &Value) -> Result<Vec<Value>> {
    let mut u = Url::parse(PERSONAL).unwrap();
    u.query_pairs_mut()
        .append_pair("key", s(&params["key"]))
        .append_pair("limit", &params["limit"].to_string());
    parse(&fetch(u.as_str())?).map_err(|_| "个人 RSS 内容无效")
}
pub fn mikan(show: &Value) -> Result<Vec<Value>> {
    let title = s(&show["title"]);
    let first = mikan_search(show, title);
    let alias = s(&show["originalTitle"]);
    if alias.is_empty() || alias == title || first.as_ref().is_ok_and(|rows| !rows.is_empty()) {
        return first;
    }
    match mikan_search(show, alias) {
        Ok(items) if items.is_empty() => first,
        result => result,
    }
}
fn mikan_page(request: impl Fn() -> reqwest::blocking::RequestBuilder) -> Result<String> {
    String::from_utf8(network::retry_read(|| network::public_bytes(request()))?)
        .map_err(|_| "来源内容无效")
}
fn mikan_search(show: &Value, title: &str) -> Result<Vec<Value>> {
    let base = "https://mikanani.me";
    let page = mikan_page(|| {
        client()
            .get(format!("{base}/Home/Search"))
            .query(&[("searchstr", title)])
    })?;
    // Unassigned releases link to /Home/Bangumi/0, which redirects to the homepage.
    static SUBJECT: LazyLock<Regex> =
        LazyLock::new(|| Regex::new(r#"/Home/Bangumi/([0-9]+)(?:["'/?#<>\s]|$)"#).unwrap());
    let mut seen = BTreeSet::new();
    for mid in SUBJECT
        .captures_iter(&page)
        .filter_map(|c| c[1].parse::<NonZeroU64>().ok())
        .filter(|id| seen.insert(*id))
        .take(5)
    {
        let doc = mikan_page(|| client().get(format!("{base}/Home/Bangumi/{mid}")))?;
        if matches(
            &format!(
                r#"https?://(?:bgm\.tv|bangumi\.tv|chii\.in)/subject/{}[/"]"#,
                num(&show["bgm"])
            ),
            &doc,
        ) {
            let mut result = parse(&network::public_feed(&format!(
                "{base}/RSS/Bangumi?bangumiId={mid}"
            ))?)?;
            result.retain(|r| {
                matches(
                    r"^https://mikanani\.me/Download/[0-9]+/[a-fA-F0-9]{40}\.torrent$",
                    s(&r["url"]),
                )
            });
            return Ok(result);
        }
    }
    Ok(vec![])
}
pub fn normalize(rows: &mut [Value]) {
    let mut votes: BTreeMap<String, BTreeMap<i64, BTreeSet<i64>>> = BTreeMap::new();
    for high in rows
        .iter()
        .filter(|r| num(&r["published"]) > 0 && !s(&r["group"]).is_empty())
    {
        for low in rows
            .iter()
            .filter(|r| num(&r["published"]) > 0 && !s(&r["group"]).is_empty())
        {
            let d = num(&high["ep"]).saturating_sub(num(&low["ep"]));
            if d >= 6
                && low["group"] != high["group"]
                && num(&high["published"]).abs_diff(num(&low["published"])) <= 36 * 3600
            {
                votes
                    .entry(s(&high["group"]).into())
                    .or_default()
                    .entry(d)
                    .or_default()
                    .insert(num(&low["ep"]));
            }
        }
    }
    for r in rows {
        if let Some(options) = votes.get(s(&r["group"])) {
            let mut deltas = options.iter().filter(|(_, set)| set.len() >= 3);
            if let Some((d, _)) = deltas.next()
                && deltas.next().is_none()
                && num(&r["ep"]) > *d
            {
                r["ep"] = json!(num(&r["ep"]) - d)
            }
        }
    }
}
#[derive(Serialize, Deserialize)]
pub struct FeedReport {
    pub items: Vec<Value>,
    pub errors: Vec<String>,
    pub warnings: Vec<String>,
}

// Preserve the original read for quality comparisons and older controllers.
pub fn releases(params: Option<&Value>, show: &Value) -> (Vec<Value>, Vec<String>) {
    let mut report = feed_report(params, show);
    report.errors.extend(report.warnings);
    (report.items, report.errors)
}

pub fn feed_report(params: Option<&Value>, show: &Value) -> FeedReport {
    let mut all = vec![];
    let mut errors = vec![];
    let mut primary_ok = false;
    let special = model::single_special(show);
    for (i, f) in rows(&show["feeds"]).iter().enumerate() {
        let url = s(&f["url"]);
        let bgm = num(&show["bgm"]);
        let fetched = if url == PERSONAL {
            params.ok_or("请先连接个人 RSS").and_then(personal)
        } else if url == model::feed(bgm) {
            network::public_feed(url).and_then(|data| parse(&data))
        } else {
            fetch(url).and_then(|data| parse(&data))
        };
        // A parsed but empty primary feed is normal before the season premieres.
        if i == 0 {
            primary_ok = fetched.is_ok();
        }
        let mut list = fetched.unwrap_or_else(|e| {
            errors.push(format!("来源 {} · {e}", i + 1));
            vec![]
        });
        if url == PERSONAL || special {
            list.retain(|r| r["bgm"] == bgm)
        }
        // A special can share its title with the main series. Never supplement
        // its dedicated subject feed or infer another numbering scheme.
        let automatic = !special && show["automatic"] == true && num(&f["offset"]) == 0;
        if automatic && i == 0 && url == model::feed(bgm) {
            match mikan(show) {
                Ok(extra) => list.extend(extra),
                Err(e) => errors.push(format!("蜜柑 · {e}")),
            }
        }
        // A verified split-season link already supplies both numbering systems.
        // Do not apply an inferred group offset a second time.
        if automatic && show["_qualitySplit"] != true {
            if bgm > 0
                && (url == PERSONAL || url == model::feed(bgm))
                && let Ok(map) = network::read(
                    client().get(format!("https://anibt.net/api/anime/groups?bgmId={bgm}")),
                )
            {
                for r in &mut list {
                    let ep = num(&r["ep"]);
                    if let Some(span) = rows(&map["data"]["seriesNumberMap"])
                        .iter()
                        .find(|x| (num(&x["seriesFrom"])..=num(&x["seriesTo"])).contains(&ep))
                    {
                        r["ep"] = json!(num(&span["episodeFrom"]) + ep - num(&span["seriesFrom"]))
                    }
                }
            }
            normalize(&mut list);
        }
        for mut r in list {
            remove(&mut r, "bgm");
            remove(&mut r, "animeTitle");
            r["index"] = json!(i);
            if url == PERSONAL || url == model::feed(bgm) {
                r["aniBT"] = json!(true)
            }
            all.push(r)
        }
    }
    let warnings = if primary_ok {
        std::mem::take(&mut errors)
    } else {
        vec![]
    };
    FeedReport {
        items: all,
        errors,
        warnings,
    }
}
