use crate::{
    Result,
    catalog::{english, terms},
    downloads::{digest, magnet},
    model::{code, matches, pattern},
    network::{client, read, text},
    num, rows, s, snapshot, var,
};
use regex::Regex;
use reqwest::Url;
use roxmltree::Document;
use scraper::{Html, Selector};
use serde_json::{Value, json};
use std::collections::BTreeSet;
use unicode_normalization::UnicodeNormalization;

#[cfg(test)]
#[path = "../tests/unit/releases/tests.rs"]
mod tests;

pub fn label() -> &'static str {
    if var("PROWLARR_URL").is_empty() && var("PROWLARR_API_KEY").is_empty() {
        "Torrents.csv"
    } else {
        "Prowlarr"
    }
}
pub fn height(title: &str) -> i64 {
    let t = title.to_lowercase();
    [2160, 1080, 720, 480]
        .into_iter()
        .find(|n| t.contains(&n.to_string()))
        .unwrap_or(if t.contains("4k") { 2160 } else { 0 })
}
pub fn rank(title: &str) -> i64 {
    height(title) * 100
        + 10 * i64::from(matches(
            "(?i)简中|中字|简体|双语|中英双字|chs|chinese",
            title,
        ))
        + i64::from(matches("(?i)hevc|[hx].?265|av1", title))
}
pub fn episode(t: &str) -> Option<(i64, i64)> {
    let c=Regex::new(r"(?i)(?:^|[^a-z0-9])(?:s(?:eason)?[ ._-]*|第)?([0-9]{1,3})(?:[ ._-]*e(?:p(?:isode)?)?[ ._]*|x|季[ ._·-]*第?)([0-9]{1,4})(?:集|话|話|v[0-9]+)?(?:$|[^a-z0-9])").unwrap().captures(t)?;
    Some((c[1].parse().ok()?, c[2].parse().ok()?))
}
// A film may itself be a special. Only the matched title can account for
// those words. A group tag, extra feature or numbered part cannot.
fn special_markers(title: &str) -> usize {
    title
        .split(|c: char| !c.is_ascii_alphabetic())
        .filter(|word| word.eq_ignore_ascii_case("bonus"))
        .count()
        + title.matches("特别篇").count()
        + title.matches("特別篇").count()
}
pub fn number(v: &Value, raw: &str) -> Option<i64> {
    let title = raw.nfkc().collect::<String>();
    if title.len() > 2048
        || title.chars().any(char::is_control)
        || matches(
            r"(?i)(?:^|[^a-z])(?:sample|teaser|trailer|preview|extras?|ost|complete|collection|compilation|pack|batch|camrip|hdcam|soundtrack|(?:part|cd|disc|disk|vol|pt)[ ._-]*\d+)(?:[^a-z]|$)|合集|全集|花絮|预告|預告|特典|分卷|样片|\.((?:exe|zip|rar|iso|apk|ass|srt|bat|mp3|jpg|torrent|lnk))$",
            &title,
        )
    {
        return None;
    }
    let markers = special_markers(&title);
    if markers > 0 && v["kind"] != "movie" {
        return None;
    }
    if v["kind"] == "av" {
        let text = title.to_ascii_uppercase().replace('_', "-");
        let mut found = false;
        for c in Regex::new(r"(?:FC2[ .-]*(?:PPV[ .-]*)?[0-9]{3,10}|(?:HEYDOUGA|1PONDO|CARIBPR?|CARIB|10MUSUME|PACOPACOMAMA)[ .-]+[0-9]{4,6}[ .-][0-9]{2,6}|(?:[0-9]{3})?[A-Z]{1,8}[ .-]?[0-9]{3,10})").unwrap().find_iter(&text){
            if let Ok(n)=code(c.as_str()){
                if n!=v["title"]||matches(r"^(?:[~+-](?:[AB]|\d+)(?:\W|$)|\.\d{3})",&text[c.end()..]){return None}
                found=true
            }
        }
        return found.then_some(1);
    }
    let reference =
        Regex::new(r"(?i)(tmdb|tvmaze|wikidata)(?:id)?[ :=_-]+(q?[1-9][0-9]{0,11})").unwrap();
    let mut tagged = false;
    for c in reference.captures_iter(&title) {
        let r = format!("{}:{}", c[1].to_lowercase(), c[2].to_uppercase());
        if r != v["ref"] {
            return None;
        }
        tagged = true;
    }
    let title = reference.replace_all(&title, " ");
    let ep=Regex::new(r"(?i)(?:s(?:eason)?[ ._-]*\d{1,3}[ ._-]*e(?:p(?:isode)?)?[ ._]*\d{1,4}|\d{1,3}x\d{1,4}|第\d+季[ ._·-]*第?\d+[集话話])").unwrap();
    let (prefix, n) = if v["kind"] == "series" {
        let token = ep.find(&title)?;
        let (season, n) = episode(&title)?;
        if season != num(&v["season"])
            || n == 0
            || num(&v["total"]) > 0 && n > num(&v["total"])
            || ep.find_iter(&title).count() != 1
            || matches(
                r"(?i)^[\s._\[\]]*(?:[-~+&,/–—]|至|到|to|and|thru|through|ep?)\s*(?:e[p]?|第)?\d{1,4}(?:$|[^a-z0-9])",
                &title[token.end()..],
            )
        {
            return None;
        }
        (&title[..token.start()], n)
    } else {
        if ep.is_match(&title) {
            return None;
        }
        (title.as_ref(), 1)
    };
    let prefix = Regex::new(r"^(?:\[[^\]]{1,50}\]\s*|【[^】]{1,50}】\s*){0,4}")
        .unwrap()
        .replace(prefix, "");
    let norm = terms(&prefix).to_lowercase();
    let year = num(&v["year"]);
    for field in ["title", "originalTitle", "_english"] {
        let name = terms(s(&v[field])).to_lowercase();
        if name.is_empty() {
            continue;
        }
        if let Some(rest) = norm.strip_prefix(&name) {
            if !rest.is_empty() && !rest.starts_with(' ') {
                continue;
            }
            if markers != special_markers(&name)
                || markers > 0
                    && matches(
                        r"(?i)(?:^| )(?:ova|oad|sp|e|ep) *[0-9]+(?: |$)|第[0-9]+[集话話]",
                        rest,
                    )
            {
                continue;
            }
            let mut words = rest.split_whitespace();
            let first = words.next();
            let dated = year > 0 && first == Some(year.to_string().as_str());
            if v["kind"] == "series" {
                if first.is_none() || dated && words.next().is_none() {
                    return Some(n);
                }
            } else if (dated || tagged)
                && !rest.split_whitespace().any(|x| {
                    x.parse::<i64>()
                        .is_ok_and(|y| (1870..=2199).contains(&y) && y != year && y != 2160)
                })
            {
                return Some(n);
            }
        }
    }
    None
}
pub fn anime_score(show: &Value, r: &Value) -> Result<i64> {
    let title = s(&r["title"]);
    if matches(
        r"(?i)\b(?:OVA|OAD|SP|NCOP|NCED)\b|剧场版|总集篇|\d+\.5\b|\d+\s*[-~]\s*\d+\]",
        title,
    ) {
        return Err("待确认集数或特别篇");
    }
    let n = num(&r["n"]);
    let end = if num(&show["end"]) > 0 {
        num(&show["end"])
    } else {
        num(&show["total"])
    };
    if n < num(&show["start"]) || end > 0 && n > end || n > 5000 {
        return Err("超出范围或已忽略");
    }
    let auto = show["automatic"] == true;
    let desc = format!("{title} {}", s(&r["resolution"]));
    if auto {
        if matches(r"(?i)(?:480|540|720|900)p\b", title)
            || !matches(r"(?i)(?:1080p?|2160p?|4K)\b", &desc)
        {
            return Err("等待高清单集");
        }
        if matches(
            r"(?i)合集|全集|合辑|\b(?:batch|pack)\b|\d+[-~～]\d+\b",
            title,
        ) {
            return Err("排除合集");
        }
    }
    if !(s(&r["url"]).starts_with("magnet:?xt=urn:bt")
        || s(&r["url"]).starts_with("https://") && s(&r["url"]).contains(".torrent"))
    {
        return Err("缺少种子链接");
    }
    if num(&show["limit"]) > 0 && num(&r["size"]) > num(&show["limit"]).saturating_mul(1048576) {
        return Err("超过大小限制");
    }
    let mut score = height(title) * 1000000
        + if matches("(?i)BDRip|BluRay", title) {
            100000
        } else {
            0
        }
        + (10 - num(&r["index"])) * 1000;
    for (field, want) in [("exclude", false), ("include", true)] {
        for rule in rows(&show[field]) {
            let p = pattern(s(rule));
            let hit = matches(p, title);
            if p != s(rule) && !p.contains("1080")
                || want && p.to_lowercase().split('|').all(|x| {
                    "chs cht 简 繁 簡 日 内封 内嵌 外挂 中文 中字 简中 繁中 简体 繁体 双语 中文字幕"
                        .split_whitespace()
                        .any(|l| l == x)
                })
            {
                score += 1000 * i64::from(hit == want)
            } else if hit != want {
                return Err(if want {
                    "缺少必需条件"
                } else {
                    "命中排除条件"
                });
            }
        }
    }
    let groups = rows(&show["groups"]);
    if let Some(i) = groups.iter().position(|g| {
        s(g).eq_ignore_ascii_case(s(&r["group"]))
            || title
                .to_lowercase()
                .contains(&format!("[{}]", s(g).to_lowercase()))
    }) {
        score += (groups.len() - i).min(50) as i64 * 1000
    }
    for (i, p) in rows(&show["prefer"]).iter().take(99).enumerate() {
        if matches(s(p), title) {
            score += (100 - i as i64) * 10
        }
    }
    score += Regex::new(r"(?i)v(\d{1,5})\b")
        .unwrap()
        .captures(&format!("{} {title}", s(&r["version"])))
        .and_then(|c| c[1].parse::<i64>().ok())
        .unwrap_or(1);
    if auto {
        let language = if r["subtitle"] == "NONE"
            || matches(r"(?i)\b(?:raw|no[ ._-]?subs?)\b|无字幕|無字幕|生肉", title)
        {
            0
        } else if matches(r"(?i)简|簡|CHS|zh[-_ ]?(?:cn|hans)|\bGB\b", title) {
            3
        } else if matches(
            r"(?i)繁|双语|雙語|中文|中字|CHT|zh[-_ ]?(?:tw|hant)|BIG5",
            title,
        ) {
            2
        } else {
            i64::from(!s(&r["subtitle"]).is_empty() || matches("内封|外挂", title))
        };
        score += (language * 2 + i64::from(desc.contains("1080"))) * 10000000000;
    }
    Ok(score)
}

fn prowlarr(q: &str, kind: &str) -> Result<Vec<Value>> {
    let base = var("PROWLARR_URL");
    let token = var("PROWLARR_API_KEY");
    if !matches(r"^[a-zA-Z0-9._~=-]{1,512}$", &token)
        || !reqwest::Url::parse(&base).is_ok_and(|u| {
            matches!(u.scheme(), "http" | "https")
                && u.username().is_empty()
                && u.password().is_none()
                && u.query().is_none()
                && u.fragment().is_none()
        })
    {
        return Err("请检查 Prowlarr 地址与 API Key");
    }
    let api = |path| {
        client()
            .get(format!("{}/api/v1/{path}", base.trim_end_matches('/')))
            .header("X-Api-Key", &token)
    };
    let data = read(api("indexer")).map_err(|_| "Prowlarr 无法连接索引服务")?;
    let ids: BTreeSet<_> = rows(&data)
        .iter()
        .filter(|x| x["enable"] == true && x["privacy"] == "public" && x["protocol"] == "torrent")
        .filter_map(|x| x["id"].as_u64().filter(|i| *i > 0))
        .collect();
    if ids.is_empty() {
        return Err("请在 Prowlarr 启用公开 BT 索引站");
    }
    let category = if kind == "movie" { "2000" } else { "5000" };
    let mut req = api("search").query(&[
        ("query", q),
        ("categories", category),
        ("type", "search"),
        ("limit", "100"),
    ]);
    for id in &ids {
        req = req.query(&[("indexerIds", id)])
    }
    let data = read(req).map_err(|_| "Prowlarr 无法连接索引服务")?;
    Ok(rows(&data)
        .iter()
        .filter(|x| {
            x["protocol"] == "torrent"
                && x["indexerId"].as_u64().is_some_and(|id| ids.contains(&id))
                && rows(&x["categories"]).iter().all(|c| {
                    num(&c["id"]) >= 100000
                        || (num(&c["id"]) / 1000) * 1000 == category.parse::<i64>().unwrap()
                })
        })
        .cloned()
        .collect())
}
fn sensitive(title: &str) -> bool {
    let token = var("PROWLARR_API_KEY");
    !token.is_empty() && title.contains(&token)
        || title.chars().any(char::is_control)
        || matches(
            r"(?i)https?://|magnet:|(?:passkey|api[_-]?key|access[_-]?token|token|authkey)\s*[=:]",
            title,
        )
}
fn indexed(query: &str, kind: &str) -> Result<Vec<Value>> {
    if sensitive(query) || query.trim().is_empty() {
        return Err("无效检索词");
    }
    if kind != "av" && label() == "Prowlarr" {
        return prowlarr(&terms(query), kind);
    }
    let d = read(
        client()
            .get("https://torrents-csv.com/service/search")
            .query(&[("q", query), ("size", "100")]),
    )
    .map_err(|_| "Torrents.csv 无法连接索引服务")?;
    d["torrents"].as_array().cloned().ok_or("无效的索引响应")
}
fn private_pages(code: &str) -> Vec<Value> {
    let mut urls = vec![];
    let db = "https://javdb.com";
    if let Ok(html) = text(client().get(format!("{db}/search")).query(&[
        ("q", code),
        ("f", "all"),
        ("locale", "zh"),
    ])) {
        let page = Html::parse_document(&html);
        for link in page.select(&Selector::parse("a[href^='/v/']").unwrap()) {
            let href = link.attr("href").unwrap_or("");
            if matches(r"^/v/[a-zA-Z0-9_-]{1,64}$", href)
                && link.text().any(|t| model_code(t, code))
            {
                urls.push(format!("{db}{href}?locale=zh"))
            }
        }
    }
    urls.truncate(3);
    urls.push(format!("https://www.javbus.com/{code}"));
    let mut out = vec![];
    for url in urls {
        let Ok(html) = text(client().get(url)) else {
            continue;
        };
        let page = Html::parse_document(&html);
        if !page
            .select(&Selector::parse("h2,h3,.panel-block,.info").unwrap())
            .any(|n| n.text().any(|t| model_code(t, code)))
        {
            continue;
        }
        for a in page.select(&Selector::parse("a[href^='magnet:']").unwrap()) {
            if let Some(hash) = magnet(a.attr("href").unwrap_or("")) {
                let title = a.text().collect::<String>();
                if number(&json!({"kind":"av","title":code}), title.trim()) == Some(1) {
                    out.push(json!({"name":title.trim(),"infohash":hash}))
                }
            }
        }
        if !out.is_empty() {
            break;
        }
    }
    out
}
fn model_code(t: &str, expected: &str) -> bool {
    code(t.trim()).is_ok_and(|x| x == expected)
}
fn tokyo(xml: &str, show: &Value) -> Result<Vec<Value>> {
    let doc = Document::parse(xml).map_err(|_| "订阅源无效")?;
    let channel = doc
        .root_element()
        .children()
        .find(|x| x.has_tag_name("channel"))
        .ok_or("订阅源无效")?;
    let mut out = vec![];
    let links = Selector::parse("a[href^='magnet:?']").unwrap();
    for item in channel
        .children()
        .filter(|x| x.has_tag_name("item"))
        .take(150)
    {
        let field = |key: &str| {
            item.children()
                .find(|x| x.has_tag_name(key))
                .and_then(|x| x.text())
                .unwrap_or("")
        };
        if field("category") != "JAV" {
            continue;
        }
        let fragment = Html::parse_fragment(field("description"));
        let mut iter = fragment.select(&links);
        let Some(href) = iter.next().and_then(|a| a.attr("href")) else {
            continue;
        };
        if iter.next().is_some() {
            continue;
        }
        let Some(hash) = magnet(href) else { continue };
        if Url::parse(href).is_ok_and(|u| {
            u.query_pairs()
                .any(|(k, v)| k == "dn" && number(show, &v) != Some(1))
        }) {
            continue;
        }
        out.push(json!({"name":field("title"),"infohash":hash}));
    }
    Ok(out)
}
fn private_index(show: &Value, mode: &str) -> Result<Vec<Value>> {
    let title = s(&show["title"]);
    crate::delivery::root("av")?;
    if mode == "torrents-csv" {
        return indexed(title, "av");
    }
    let mut result = vec![];
    let mut success = false;
    for index in 0..4 {
        let list=match index{
            0=>indexed(title,"av"),
            1=>read(client().get("https://apibay.org/q.php").query(&[("q",title),("cat","500")])).map(|d|
                rows(&d).iter().filter(|v|!matches!(s(&v["status"]),"banned"|"deleted")&&s(&v["category"]).starts_with('5')).map(|v|json!({"name":v["name"],"infohash":v["info_hash"],"seeders":s(&v["seeders"]).parse::<u32>().ok()})).collect()),
            2=>read(client().get("https://api.knaben.org/v2/search").query(&[("q",title),("o","seeders"),("s","100"),("xxx","")])).map(|d|
                rows(&d["hits"]).iter().take(100).filter(|v|v["category"]=="XXX"&&["unsafe","banned"].iter().all(|k|v[*k].is_null()||v[*k]==false)).map(|v|{
                    let mut item=v.clone();item["seeders"]=v.get("liveSeeders").unwrap_or(&v["seeders"]).clone();item
                }).collect()),
            _=>text(client().get("https://www.tokyotosho.info/rss.php").query(&[("terms",title),("filter","15")])).and_then(|xml|tokyo(&xml,show)),
        };
        if let Ok(items) = list {
            success = true;
            for item in items {
                let name = catalog_title(&item);
                if item["private"] == true
                    || item.get("privacy").is_some() && item["privacy"] != "public"
                    || item.get("protocol").is_some() && item["protocol"] != "torrent"
                    || sensitive(name)
                    || number(show, name) != Some(1)
                {
                    continue;
                }
                let Some(hash) = digest(s(&item["infohash"])).or_else(|| digest(s(&item["hash"])))
                else {
                    continue;
                };
                if !rows(&show["_exclude"]).contains(&json!(hash)) {
                    result.push(item)
                }
            }
            if result.iter().any(|x| x["seeders"] != 0) {
                break;
            }
        }
    }
    if success {
        Ok(result)
    } else {
        Err("私密索引暂时不可用")
    }
}
pub fn search(st: &Value, show: &mut Value) -> Result<Vec<Value>> {
    #[cfg(test)]
    if crate::tests::fixture() {
        return Ok(crate::tests::releases(show));
    }
    let kind = s(&show["kind"]).to_string();
    let mut source = vec![];
    if kind == "av" {
        let mode = snapshot::av_mode(st);
        let title = s(&show["title"]);
        if !matches!(mode.as_str(), "multi" | "javdb-javbus" | "torrents-csv") {
            return Err("私密订阅来源配置无效，请检查 AV_SOURCE");
        }
        if mode != "torrents-csv" {
            source = private_pages(title);
            source.retain(|r| !rows(&show["_exclude"]).contains(&r["infohash"]));
        }
        if mode != "javdb-javbus" && source.is_empty() {
            source = private_index(show, &mode)?;
        }
    } else {
        let mut seen = BTreeSet::new();
        for field in ["originalTitle", "title", "_english"] {
            if field == "_english" {
                if !source.is_empty() {
                    break;
                }
                if let Some(alias) = english(show) {
                    show["_english"] = json!(alias)
                }
            }
            let query = s(&show[field]);
            if query.is_empty() || !seen.insert(query.to_lowercase()) {
                continue;
            }
            let list = indexed(query, &kind)?;
            source.extend(
                list.into_iter()
                    .filter(|x| number(show, catalog_title(x)).is_some()),
            );
        }
    }
    let mut out = vec![];
    let mut seen = BTreeSet::new();
    for item in source {
        let title = catalog_title(&item);
        if item["private"] == true
            || item.get("privacy").is_some() && item["privacy"] != "public"
            || item.get("protocol").is_some() && item["protocol"] != "torrent"
            || sensitive(title)
            || number(show, title).is_none()
        {
            continue;
        }
        let Some(hash) = ["infohash", "infoHash", "hash"]
            .iter()
            .find_map(|k| digest(s(&item[*k])))
            .or_else(|| magnet(s(&item["magnetUrl"])))
        else {
            continue;
        };
        if !seen.insert(hash.clone()) {
            continue;
        }
        if [("tmdbId", "tmdb:"), ("tvMazeId", "tvmaze:")]
            .iter()
            .any(|(key, prefix)| {
                num(&item[*key]) > 0
                    && s(&show["ref"]).starts_with(prefix)
                    && format!("{prefix}{}", item[*key]) != show["ref"]
            })
        {
            continue;
        }
        let mut v = json!({"title":if kind=="av"{s(&show["title"])}else{title},"url":format!("magnet:?xt=urn:btih:{hash}"),"score":rank(title),"size":num(item.get("size_bytes").unwrap_or(&item["size"]))});
        if let Some(n) = item["seeders"].as_u64() {
            v["seeders"] = json!(n)
        }
        out.push(v)
    }
    Ok(out)
}
fn catalog_title(v: &Value) -> &str {
    v["name"].as_str().unwrap_or(s(&v["title"]))
}
