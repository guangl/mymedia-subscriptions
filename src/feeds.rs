use crate::{
    Result, Service, entries,
    model::{self, PERSONAL, matches},
    network::{self, client, fetch, text},
    now, num, remove, rows, s, write_json,
};
use base64::{Engine, engine::general_purpose::STANDARD};
use chrono::DateTime;
use regex::Regex;
use reqwest::Url;
use roxmltree::Document;
use serde_json::{Value, json};
use std::{
    collections::{BTreeMap, BTreeSet},
    fs,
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
        output.push(json!({"published":DateTime::parse_from_rfc2822(field("pubDate")).map(|x|x.timestamp()).unwrap_or(0),"title":title,"url":url,"group":field("groupName"),"subtitle":field("subtitle"),"resolution":field("resolution"),"version":field("version"),"ep":ep,"bgm":bgm,"animeTitle":field("animeTitle"),"size":size}))
    }
    Ok(output)
}
fn credentials(link: &str) -> Result<Value> {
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
fn personal(params: &Value) -> Result<Vec<Value>> {
    let mut u = Url::parse(PERSONAL).unwrap();
    u.query_pairs_mut()
        .append_pair("key", s(&params["key"]))
        .append_pair("limit", &params["limit"].to_string());
    parse(&fetch(u.as_str())?).map_err(|_| "个人 RSS 内容无效")
}
pub fn sync(service: &Service, b: &Value) -> Result<()> {
    let _guard = service.writer.lock().unwrap();
    let mut st = service.read();
    let path = service.path.with_extension("anibt");
    if b["disconnect"] == true {
        let mut paused = rows(&st["anibtPaused"]).to_vec();
        for (k, show) in st["shows"].as_object_mut().unwrap() {
            if show["enabled"] == true && rows(&show["feeds"]).iter().any(|f| f["url"] == PERSONAL)
            {
                paused.push(json!(k));
                show["enabled"] = json!(false)
            }
        }
        st["anibtPaused"] = json!(paused);
        service.commit(&st)?;
        if path.exists() {
            fs::remove_file(path).map_err(|_| "无法移除个人 RSS")?
        }
        *service.personal.lock().unwrap() = json!({"connected":false});
        return Ok(());
    }
    let params = if let Some(link) = b["link"].as_str() {
        credentials(link)?
    } else {
        serde_json::from_slice(&fs::read(&path).map_err(|_| "请先连接个人 RSS")?)
            .map_err(|_| "个人 RSS 无效")?
    };
    let items = personal(&params)?;
    let mut found = BTreeSet::new();
    let mut skipped = 0;
    let mut added = 0;
    for key in rows(&st["anibtPaused"]).to_vec() {
        if st["shows"][s(&key)].is_object() {
            st["shows"][s(&key)]["enabled"] = json!(true)
        }
    }
    remove(&mut st, "anibtPaused");
    for r in items {
        let bgm = num(&r["bgm"]);
        if !(1..=99999999).contains(&bgm)
            || s(&r["animeTitle"]).is_empty()
            || !matches(
                r"^(?:https://anibt\.net/api/torrent/rel_[a-zA-Z0-9_-]+\.torrent$|magnet:\?xt=urn:bt)",
                s(&r["url"]),
            )
        {
            skipped += 1;
            continue;
        }
        if !found.insert(bgm)
            || rows(&st["anibtIgnored"]).contains(&json!(bgm))
            || entries(&st["shows"]).any(|(_, v)| v["bgm"] == bgm)
        {
            continue;
        }
        if let Ok(mut v) = model::build(
            &json!({"kind":"anime","title":r["animeTitle"],"bgm":bgm}),
            false,
            false,
        ) {
            v["feeds"][0]["url"] = json!(PERSONAL);
            if model::insert(&mut st, "", v).is_ok() {
                added += 1
            }
        }
    }
    if b["link"].is_string() {
        write_json(&path, &params)?
    }
    service.commit(&st)?;
    *service.personal.lock().unwrap() =
        json!({"connected":true,"at":now(),"added":added,"matched":found.len(),"skipped":skipped});
    let _ = service.wake.try_send(());
    Ok(())
}
fn mikan(show: &Value) -> Result<Vec<Value>> {
    let base = "https://mikanani.me";
    let page = text(
        client()
            .get(format!("{base}/Home/Search"))
            .query(&[("searchstr", s(&show["title"]))]),
    )?;
    for c in Regex::new(r#"/Home/Bangumi/(\d+)"#)
        .unwrap()
        .captures_iter(&page)
        .take(5)
    {
        let mid = &c[1];
        let doc = text(client().get(format!("{base}/Home/Bangumi/{mid}")))?;
        if matches(
            &format!(
                r#"https?://(?:bgm\.tv|bangumi\.tv|chii\.in)/subject/{}[/"]"#,
                num(&show["bgm"])
            ),
            &doc,
        ) {
            let mut result = parse(&fetch(&format!("{base}/RSS/Bangumi?bangumiId={mid}"))?)?;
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
fn normalize(rows: &mut [Value]) {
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
pub fn releases(service: &Service, show: &Value) -> (Vec<Value>, Vec<String>) {
    let mut all = vec![];
    let mut errors = vec![];
    for (i, f) in rows(&show["feeds"]).iter().enumerate() {
        let url = s(&f["url"]);
        let bgm = num(&show["bgm"]);
        let fetched = if url == PERSONAL {
            fs::read(service.path.with_extension("anibt"))
                .ok()
                .and_then(|data| serde_json::from_slice(&data).ok())
                .ok_or("请先连接个人 RSS")
                .and_then(|params| personal(&params))
        } else {
            fetch(url).and_then(|data| parse(&data))
        };
        let mut list = fetched.unwrap_or_else(|e| {
            errors.push(format!("来源 {} · {e}", i + 1));
            vec![]
        });
        if url == PERSONAL {
            list.retain(|r| r["bgm"] == bgm)
        }
        let automatic = show["automatic"] == true && num(&f["offset"]) == 0;
        if automatic
            && i == 0
            && url == model::feed(bgm)
            && let Ok(extra) = mikan(show)
        {
            list.extend(extra)
        }
        if automatic {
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
    (all, errors)
}

#[cfg(test)]
#[path = "../tests/unit/feeds/tests.rs"]
mod tests;
