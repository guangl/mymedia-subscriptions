use crate::{
    Result, Service, catalog, entries, id, merge,
    model::{self, matches},
    network::{client, lookup, text, tmdb},
    now, num, remove, rows, s,
};
use regex::Regex;
use scraper::{ElementRef, Html, Selector};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::collections::{BTreeMap, BTreeSet};
use unicode_normalization::UnicodeNormalization;

const PRIVATE_ERROR: &str = "私密人物来源暂不可用或需验证";

fn digest(text: &str) -> String {
    Sha256::digest(text.as_bytes())
        .iter()
        .map(|x| format!("{x:02x}"))
        .collect()
}

fn marker(work: &Value) -> String {
    let reference = s(&work["ref"]);
    if reference.starts_with("av:") {
        digest(reference)
    } else {
        format!("{reference}:{}", work["season"])
    }
}
fn valid(kind: &str, r: &str) -> bool {
    matches(
        match kind {
            "movie" => r"^(?:tmdb:|wikidata:Q)[1-9][0-9]{0,11}$",
            "series" => r"^(?:tmdb:|tvmaze:)[1-9][0-9]{0,11}$",
            _ => r"^(?:(?:javdb|javbus):[a-zA-Z0-9_-]{1,64}|javdatabase:[a-z0-9-]{1,64})$",
        },
        r,
    )
}
fn name(v: &Value) -> Result<String> {
    let raw = s(v);
    if raw.trim().is_empty() || raw.chars().count() > 120 || raw.chars().any(char::is_control) {
        return Err("请输入不超过 120 个字符的人物姓名");
    }
    Ok(raw.split_whitespace().collect::<Vec<_>>().join(" "))
}
fn profile_name(raw: &str) -> Result<String> {
    let value = raw
        .nfkc()
        .collect::<String>()
        .split_whitespace()
        .collect::<Vec<_>>()
        .join(" ");
    if value.chars().count() > 96
        || !value.chars().any(char::is_alphabetic)
        || value.contains(['<', '>', '/', '\\', ':', '?', '#', '&', '='])
    {
        return Err(PRIVATE_ERROR);
    }
    Ok(value)
}

struct Profile {
    display: String,
    native: String,
    aliases: Value,
}

fn profile(page: &Html, url: &str) -> Result<Profile> {
    let canonical: Vec<_> = page
        .select(&Selector::parse("head link[rel=canonical]").unwrap())
        .filter_map(|n| n.attr("href"))
        .collect();
    if canonical != [url] {
        return Err(PRIVATE_ERROR);
    }
    let mut names = page
        .select(&Selector::parse("main .entry-content h1.idol-name").unwrap())
        .map(|node| {
            profile_name(
                node.text()
                    .collect::<String>()
                    .trim()
                    .trim_end_matches(" - JAV Profile"),
            )
        })
        .collect::<Result<BTreeSet<_>>>()?;
    let mut native = page
        .select(&Selector::parse("main .entry-content p > b").unwrap())
        .filter(|node| node.text().collect::<String>().trim() == "JP:")
        .filter_map(|node| node.next_sibling()?.value().as_text())
        .map(|text| profile_name(text))
        .collect::<Result<BTreeSet<_>>>()?;
    if names.len() != 1 || native.len() > 1 {
        return Err(PRIVATE_ERROR);
    }
    let display = names.pop_first().unwrap();
    let native = native.pop_first().unwrap_or_else(|| display.clone());
    let aliases = json!(BTreeSet::from([
        digest(&display.to_lowercase()),
        digest(&native.to_lowercase())
    ]));
    Ok(Profile {
        display,
        native,
        aliases,
    })
}

fn database_url(key: &str) -> Result<String> {
    if !matches("^[a-z0-9]+(?:-[a-z0-9]+)*$", key) {
        return Err(PRIVATE_ERROR);
    }
    Ok(format!("https://www.javdatabase.com/idols/{key}/"))
}

fn search(kind: &str, q: &str) -> Result<Value> {
    #[cfg(test)]
    if crate::tests::fixture() {
        return Ok(crate::tests::persons(kind, q));
    }
    let private = PRIVATE_ERROR;
    if kind == "av"
        && let Some(c) = Regex::new(r"^https://www\.javdatabase\.com/idols/([a-z0-9-]{1,64})/?$")
            .unwrap()
            .captures(q)
    {
        let url = database_url(&c[1])?;
        let html = text(client().get(&url)).map_err(|_| private)?;
        let owner = profile(&Html::parse_document(&html), &url)?;
        return Ok(
            json!([{"name":owner.native,"ref":format!("javdatabase:{}",&c[1]),"hint":format!("JavDatabase · {}",owner.display)}]),
        );
    }
    if matches(r"(?i)[/\\]|%2f|%5c", &q.nfkc().collect::<String>()) {
        return Err("请输入有效的人物姓名或受支持的演员主页");
    }
    let mut list = vec![];
    if kind == "av" {
        let html = text(client().get("https://javdb.com/search").query(&[
            ("q", q),
            ("f", "actor"),
            ("locale", "zh"),
        ]))
        .map_err(|_| private)?;
        let page = Html::parse_document(&html);
        for a in page.select(&Selector::parse("a[href^='/actors/']").unwrap()) {
            let key = a.attr("href").unwrap().trim_start_matches("/actors/");
            let r = format!("javdb:{key}");
            if valid(kind, &r) && a.text().any(|t| t.trim().eq_ignore_ascii_case(q)) {
                list.push(json!({"name":q,"ref":r,"hint":""}))
            }
        }
        return Ok(json!(list));
    }
    match catalog::source(kind) {
        "wikidata" => {
            for e in catalog::wiki(q, json!({"op":"wiki_people","query":q}))? {
                if catalog::claims(&e, "P31").any(|x| x["id"] == "Q5") {
                    list.push(json!({"name":catalog::localized(&e,"labels"),"ref":format!("wikidata:{}",s(&e["id"])),"hint":catalog::localized(&e,"descriptions")}))
                }
            }
        }
        "tvmaze" => {
            let data = lookup(
                json!({"op":"maze_people","query":q}),
                client()
                    .get("https://api.tvmaze.com/search/people")
                    .query(&[("q", q)]),
            )?;
            for item in rows(&data).iter().take(20) {
                let p = &item["person"];
                let hint = [s(&p["country"]["name"]), s(&p["birthday"])]
                    .into_iter()
                    .filter(|x| !x.is_empty())
                    .collect::<Vec<_>>()
                    .join(" · ");
                list.push(json!({"name":p["name"],"ref":format!("tvmaze:{}",p["id"]),"hint":hint}))
            }
        }
        _ => {
            let data = lookup(
                json!({"op":"tmdb_people","query":q}),
                tmdb("search/person").query(&[("query", q), ("include_adult", "false")]),
            )?;
            for p in rows(&data["results"])
                .iter()
                .filter(|x| x["adult"] != true)
                .take(20)
            {
                let hint = rows(&p["known_for"])
                    .iter()
                    .filter(|x| x["adult"] != true)
                    .take(3)
                    .map(|x| catalog::first(&[&x["title"], &x["name"]]))
                    .collect::<Vec<_>>()
                    .join("、");
                list.push(json!({"name":catalog::first(&[&p["name"],&p["original_name"]]),"ref":format!("tmdb:{}",p["id"]),"hint":hint}))
            }
        }
    }
    list.retain(|r| valid(kind, s(&r["ref"])) && name(&r["name"]).is_ok());
    Ok(json!(list))
}
fn private_works(site: &str, key: &str, rule: &Value, aliases: &mut Value) -> Result<Vec<Value>> {
    let err = PRIVATE_ERROR;
    let (base, selector) = match site {
        "javdatabase" => (
            database_url(key)?,
            "main .entry-content .facetwp-template .card .pcard a.cut-text",
        ),
        "javdb" => (
            format!("https://javdb.com/actors/{key}"),
            ".movie-list a[href^='/v/'] .video-title strong",
        ),
        _ => (
            format!("https://www.javbus.com/star/{key}"),
            "a.movie-box date",
        ),
    };
    let mut out = vec![];
    let mut seen = BTreeSet::new();
    let date_selector = Selector::parse(".meta, date").unwrap();
    for i in 1..=100 {
        let url = match site {
            "javdatabase" if i > 1 => format!("{base}?ipage={i}"),
            "javdb" if i == 1 => format!("{base}?locale=zh"),
            "javdb" => format!("{base}?page={i}&locale=zh"),
            _ if i == 1 => base.clone(),
            _ => format!("{base}/{i}"),
        };
        let html = text(client().get(&url)).map_err(|_| err)?;
        let doc = Html::parse_document(&html);
        if site == "javdatabase" {
            let owner = profile(&doc, &url)?;
            if !rule["name"].is_null()
                && !rows(&owner.aliases).contains(&json!(digest(
                    &profile_name(s(&rule["name"]))?.to_lowercase()
                )))
                || !aliases.is_null() && *aliases != owner.aliases
            {
                return Err(err);
            }
            *aliases = owner.aliases;
        } else {
            let canonical = doc
                .select(&Selector::parse("link[rel=canonical]").unwrap())
                .next()
                .and_then(|a| a.attr("href"))
                .ok_or(err)?;
            let resolved = reqwest::Url::parse(&url)
                .unwrap()
                .join(canonical)
                .ok()
                .ok_or(err)?;
            if ![base.as_str(), url.as_str()]
                .iter()
                .any(|x| x.split('?').next() == resolved.as_str().split('?').next())
            {
                return Err(err);
            }
        }
        let old = out.len();
        for node in doc.select(&Selector::parse(selector).unwrap()) {
            if let Ok(code) = model::code(node.text().collect::<String>().trim())
                && seen.insert(code.clone())
            {
                if site == "javdatabase" {
                    let link = node.attr("href").unwrap_or("");
                    let path = link
                        .strip_prefix("https://www.javdatabase.com")
                        .unwrap_or(link);
                    let linked = path
                        .strip_prefix("/movies/")
                        .and_then(|name| name.strip_suffix('/'))
                        .and_then(|name| model::code(name).ok());
                    if linked.as_ref() != Some(&code) {
                        return Err(err);
                    }
                }
                let mut work = json!({"kind":"av","title":code,"ref":format!("av:{code}")});
                let dates = node
                    .ancestors()
                    .filter_map(ElementRef::wrap)
                    .find(|n| n.value().name() == "a")
                    .into_iter()
                    .flat_map(|a| a.select(&date_selector))
                    .flat_map(|n| n.text())
                    .filter_map(|text| model::date(&json!(text.trim())))
                    .collect::<BTreeSet<_>>();
                if dates.len() == 1 {
                    work["releaseDate"] = json!(dates.first().unwrap().to_string());
                }
                out.push(work)
            }
        }
        if out.len() == old {
            return Err(err);
        }
        if !doc
            .select(
                &Selector::parse("a[rel=next],a.pagination-next,.pagination a.page-link").unwrap(),
            )
            .any(|a| {
                a.attr("href").is_some_and(|h| {
                    h.contains(&format!("page={}", i + 1)) || h.ends_with(&format!("/{}", i + 1))
                })
            })
        {
            return Ok(out);
        }
    }
    Err(err)
}
fn credits(rule: &Value, _refresh: bool, aliases: &mut Value) -> Result<Vec<Value>> {
    let kind = s(&rule["kind"]);
    let director = rule["role"] == "director";
    let reference = s(&rule["ref"]);
    if !valid(kind, reference) {
        return Err("无效的人物编号，请重新搜索");
    }
    #[cfg(test)]
    if crate::tests::fixture() {
        return Ok(crate::tests::works(kind, _refresh));
    }
    let (provider, key) = reference.split_once(':').unwrap();
    let mut works = vec![];
    if kind == "av" {
        return private_works(provider, key, rule, aliases);
    }
    if provider == "wikidata" {
        for item in catalog::wiki(
            key,
            json!({"op":"wiki_credits","id":key,"director":director}),
        )? {
            if catalog::claims(&item, if director { "P57" } else { "P161" }).any(|c| c["id"] == key)
                && let Some(v) = catalog::film(&item)
            {
                works.push(v)
            }
        }
        return Ok(works);
    }
    let id = key.parse::<i64>().ok().ok_or("无效的人物编号")?;
    if provider == "tvmaze" {
        let mut shows = BTreeMap::<i64, BTreeSet<i64>>::new();
        for guest in [false, true] {
            let path = if guest {
                "guestcastcredits?embed=episode"
            } else {
                "castcredits?embed=show"
            };
            let data = lookup(
                json!({"op":"maze_credits","id":id,"guest":guest}),
                client().get(format!("https://api.tvmaze.com/people/{id}/{path}")),
            )?;
            for row in rows(&data).iter().filter(|r| r["self"] != true) {
                let ep = &row["_embedded"]["episode"];
                let item = if guest { ep } else { row };
                let Some(uid) = s(&item["_links"]["show"]["href"])
                    .strip_prefix("https://api.tvmaze.com/shows/")
                    .and_then(|n| n.parse::<i64>().ok())
                else {
                    continue;
                };
                if guest && ep["type"] == "regular" {
                    shows.entry(uid).or_default().insert(num(&ep["season"]));
                }
                if !guest && row["_embedded"]["show"]["id"] == uid {
                    shows.entry(uid).or_default().insert(0);
                }
            }
        }
        for (uid, confirmed) in shows.into_iter().rev().take(10) {
            let v = catalog::maze_show(uid)?;
            if !matches!(s(&v["type"]), "Scripted" | "Animation") {
                continue;
            }
            let seasons = rows(&v["_embedded"]["seasons"]);
            for season in seasons {
                let sn = num(&season["number"]);
                if sn > 0
                    && (confirmed.contains(&sn) || seasons.len() == 1 && confirmed.contains(&0))
                {
                    works.push(catalog::video(kind, &v, sn))
                }
            }
        }
    } else {
        let movie = kind == "movie";
        let path = if movie { "movie_credits" } else { "tv_credits" };
        let data = lookup(
            json!({"op":"tmdb_credits","id":id,"movie":movie}),
            tmdb(&format!("person/{id}")).query(&[("append_to_response", path)]),
        )?;
        if data["id"] != id
            || data["adult"] == true
            || !data[path]["id"].is_null() && data[path]["id"] != id
        {
            return Err("TMDB 人物资料不匹配");
        }
        let mut candidates = rows(&data[path][if director { "crew" } else { "cast" }])
            .iter()
            .filter(|r| {
                r["adult"] != true
                    && if director {
                        r["job"] == "Director"
                    } else {
                        !matches(
                            r"(?i)^(self|himself|herself|themselves)\b|archive footage",
                            s(&r["character"]),
                        )
                    }
            })
            .collect::<Vec<_>>();
        candidates.sort_by_key(|r| {
            std::cmp::Reverse(
                s(&r[if movie {
                    "release_date"
                } else {
                    "first_air_date"
                }])
                .to_string(),
            )
        });
        for item in candidates.into_iter().take(if movie { 48 } else { 10 }) {
            if movie {
                works.push(catalog::video(kind, item, 1));
                continue;
            }
            let key = s(&item["credit_id"]);
            if !matches("^[0-9a-f]{24}$", key)
                || rows(&item["genre_ids"])
                    .iter()
                    .any(|x| matches!(num(x), 10763 | 10764 | 10767))
            {
                continue;
            }
            let credit = lookup(
                json!({"op":"tmdb_credit","id":key}),
                tmdb(&format!("credit/{key}")),
            )?;
            if credit["id"] != key
                || credit["person"]["id"] != id
                || credit["media"]["id"] != item["id"]
                || credit["media_type"] != "tv"
                || credit["credit_type"] != "cast"
            {
                return Err("TMDB 演出资料不匹配");
            }
            for k in ["seasons", "episodes"] {
                for row in rows(credit["media"].get(k).unwrap_or(&credit[k])) {
                    if row["episode_type"] != "special"
                        && (row["show_id"].is_null() || row["show_id"] == item["id"])
                    {
                        works.push(catalog::video(kind, item, num(&row["season_number"])))
                    }
                }
            }
        }
    }
    Ok(works)
}
fn seen(rule: &mut Value, m: &str) {
    if !rows(&rule["seen"]).contains(&json!(m)) {
        rule["seen"].as_array_mut().unwrap().push(json!(m))
    }
}
pub fn remember(st: &mut Value, v: &Value) {
    let m = marker(v);
    for r in st["people"]
        .as_object_mut()
        .unwrap()
        .values_mut()
        .filter(|r| r["kind"] == v["kind"])
    {
        seen(r, &m);
        remove(&mut r["_pending"], &m)
    }
}
fn append(st: &mut Value, r: &mut Value, v: Value) {
    let m = marker(&v);
    if rows(&r["seen"]).contains(&json!(m)) {
        return;
    }
    if model::insert(st, "", v).is_ok() {
        r["added"] = json!(num(&r["added"]) + 1)
    }
    seen(r, &m)
}
fn collect_works(
    data: Vec<Value>,
    rule: &Value,
    op: &str,
    private: bool,
) -> (Vec<Value>, BTreeSet<String>) {
    let mut unique = BTreeSet::new();
    let mut works = vec![];
    let kind = s(&rule["kind"]);
    for v in data {
        if v["kind"] == kind
            && let Ok(mut show) = model::build(&v, false, private)
            && unique.insert(marker(&show))
        {
            if op == "works" && show["releaseDate"].is_string() {
                show["upcoming"] = json!(model::upcoming(&show["releaseDate"]))
            }
            if rule["includeFC2"] == true || !s(&show["ref"]).starts_with("av:FC2-") {
                works.push(show)
            }
        }
    }
    (works, unique)
}

pub fn command(service: &Service, b: &Value, automatic: bool) -> Result<Value> {
    let op = s(&b["op"]);
    let key = s(&b["key"]);
    let st = service.read();
    let manage = matches!(op, "toggle" | "refresh" | "unfollow");
    let rule = if manage { &st["people"][key] } else { b };
    let kind = s(&rule["kind"]);
    let role = s(&rule["role"]);
    if manage && (!rule.is_object() || kind == "av" && !service.private) {
        return Err("人物订阅不存在");
    }
    if !matches!(
        (kind, role),
        ("movie", "director" | "actor") | ("series", "actor") | ("av", "actress")
    ) {
        return Err("请选择对应的媒体类型和人物身份");
    }
    if kind == "av" && !service.private {
        return Err("旧订阅已保留待迁移，请按电影名称重新搜索");
    }
    if op == "search" {
        return search(kind, &name(&b["q"])?);
    }
    if op == "refresh" && rule["enabled"] != true {
        return Err("人物订阅不存在或已暂停");
    }
    let mut error = "";
    let mut works = vec![];
    let mut unique = BTreeSet::new();
    let mut aliases = if manage {
        rule["_profile"].clone()
    } else {
        Value::Null
    };
    if matches!(op, "works" | "follow" | "refresh") {
        match credits(rule, op == "refresh", &mut aliases) {
            Ok(data) => {
                (works, unique) = collect_works(data, rule, op, service.private);
            }
            Err(e) if op == "refresh" => {
                error = if kind == "av" {
                    "私密人物来源暂不可用或需验证"
                } else {
                    e
                }
            }
            Err(e) => return Err(e),
        }
        if op == "works" {
            return Ok(json!(works));
        }
        if unique.is_empty() && error.is_empty() {
            error = "暂无可确认的相关作品"
        }
    }
    let _guard = service.writer.lock().unwrap();
    let mut next = service.read();
    let ok = json!({"ok":true});
    if manage && next["people"][key] != *rule || automatic && next["live"] != true {
        return Ok(ok);
    }
    match op {
        "follow" => {
            if !error.is_empty() {
                return Err(error);
            }
            if entries(&next["people"])
                .any(|(_, x)| x["kind"] == kind && x["role"] == role && x["ref"] == b["ref"])
            {
                return Err("已订阅该人物的这类作品");
            }
            let mut r = json!({"kind":kind,"role":role,"ref":b["ref"],"name":name(&b["name"])?,"seen":unique,"at":now(),"enabled":true,"added":0,"error":""});
            if kind == "av" {
                r["_fullCredits"] = json!(true);
                if !aliases.is_null() {
                    r["_profile"] = aliases;
                }
                r["includeFC2"] = json!(b["includeFC2"] == true);
                if !b["creditFilter"].is_null() {
                    if !matches!(s(&b["creditFilter"]), "all" | "solo") {
                        return Err("无效的作品筛选");
                    }
                    r["creditFilter"] = b["creditFilter"].clone()
                }
            }
            next["people"][id()] = r
        }
        "toggle" => {
            next["people"][key]["enabled"] =
                json!(b["enabled"].as_bool().ok_or("请指定是否启用人物订阅")?);
            remove(&mut next["people"][key], "_pending");
        }
        "unfollow" => remove(&mut next["people"], key),
        "refresh" => {
            let mut r = rule.clone();
            if error.is_empty() && !aliases.is_null() {
                r["_profile"] = aliases;
            }
            if kind == "av" && r["_fullCredits"] != true && !works.is_empty() {
                let mut baseline = false;
                for v in &works {
                    let m = marker(v);
                    baseline |= rows(&r["seen"]).contains(&json!(m));
                    if baseline {
                        seen(&mut r, &m)
                    }
                }
                if !baseline {
                    for m in &unique {
                        seen(&mut r, m)
                    }
                }
                r["_fullCredits"] = json!(true)
            }
            // A failed lookup cannot establish that pending credits disappeared.
            if error.is_empty()
                && let Some(p) = r["_pending"].as_object_mut()
            {
                p.retain(|k, _| unique.contains(k))
            }
            for v in works {
                let m = marker(&v);
                if rows(&r["seen"]).contains(&json!(m)) {
                    continue;
                }
                if kind == "av" && r["creditFilter"].is_string() && !service.preview {
                    if r["_pending"][&m].is_null() {
                        r["_pending"][&m] = v
                    }
                } else {
                    append(&mut next, &mut r, v)
                }
            }
            merge(&mut r, json!({"at":now(),"error":error}));
            next["people"][key] = r
        }
        _ => return Err("未知的人物订阅操作"),
    }
    service.commit(&next)?;
    if !automatic {
        let _ = service.wake.try_send(());
    }
    Ok(ok)
}
pub fn pending(st: &Value, private: bool) -> Value {
    if !private || st["live"] != true {
        return json!([]);
    }
    Value::Array(
        entries(&st["people"])
            .filter(|(_, r)| r["enabled"] == true && r["kind"] == "av")
            .flat_map(|(k, r)| {
                entries(&r["_pending"])
                    .filter(|(key, v)| {
                        num(&v["_due"]) <= now() && !rows(&r["seen"]).contains(&json!(key))
                    })
                    .map(move |(_, v)| json!({"rule":k,"kind":"av","ref":v["ref"]}))
            })
            .take(2)
            .collect(),
    )
}
pub fn resolve(st: &mut Value, b: &Value, private: bool) -> Result<()> {
    if !private || st["live"] != true {
        return Ok(());
    }
    if b["rule"].is_null() {
        let k = s(&b["key"]);
        let v = &st["shows"][k];
        if v["kind"] == "av"
            && v["enabled"] == true
            && v["ref"] == b["ref"]
            && model::upcoming(&b["date"])
            && model::date(&v["releaseDate"]) < model::date(&b["date"])
            && model::busy(st, k).is_empty()
        {
            st["shows"][k]["releaseDate"] = b["date"].clone();
            merge(&mut st["status"][k], json!({"at":0,"errors":[]}))
        }
        return Ok(());
    }
    let k = s(&b["rule"]);
    let mut r = st["people"][k].clone();
    let m = marker(b);
    let mut v = r["_pending"][&m].clone();
    if r["enabled"] != true || v.is_null() || v["ref"] != b["ref"] {
        return Ok(());
    }
    if r["creditFilter"] == "solo" && b["solo"] == false {
        seen(&mut r, &m)
    } else if model::date(&b["date"])
        .or(model::date(&v["releaseDate"]))
        .is_none()
        || r["creditFilter"] == "solo" && b["solo"] != true
    {
        st["people"][k]["_pending"][&m]["_due"] = json!(now() + 900);
        return Ok(());
    } else {
        remove(&mut v, "_due");
        if model::date(&b["date"]) > model::date(&v["releaseDate"]) {
            v["releaseDate"] = b["date"].clone()
        }
        append(st, &mut r, v)
    }
    remove(&mut r["_pending"], &m);
    st["people"][k] = r;
    Ok(())
}

#[cfg(test)]
#[path = "../tests/unit/people/tests.rs"]
mod tests;
