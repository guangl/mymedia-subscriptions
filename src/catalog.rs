use crate::{
    Result,
    model::{self, matches},
    network::{client, read, send, tmdb},
    num, rows, s, var,
};
use chrono::{DateTime, Datelike, Duration, Utc};
use ferrous_opencc::{OpenCC, config::BuiltinConfig};
use regex::Regex;
use serde_json::{Value, json};
use std::collections::{BTreeMap, BTreeSet};
use std::sync::LazyLock;
use unicode_normalization::UnicodeNormalization;

pub fn terms(t: &str) -> String {
    let text = t
        .nfkc()
        .collect::<String>()
        .replace(['\'', '’', '‘', 'ʼ', '\x60'], "");
    let mut result = String::new();
    let mut previous = ' ';
    for part in text
        .split(|c: char| !c.is_alphanumeric())
        .filter(|p| !p.is_empty())
    {
        let first = part.chars().next().unwrap();
        let cjk = |x: char| matches!(x,'\u{3040}'..='\u{30ff}'|'\u{3400}'..='\u{9fff}');
        if !result.is_empty()
            && !(cjk(previous) && (cjk(first) || first.is_numeric())
                || previous.is_numeric() && cjk(first))
        {
            result.push(' ')
        }
        result.push_str(part);
        previous = part.chars().last().unwrap();
    }
    result
}
pub fn source(kind: &str) -> &'static str {
    if !var("TMDB_API_KEY").is_empty() {
        "tmdb"
    } else if kind == "movie" {
        "wikidata"
    } else {
        "tvmaze"
    }
}
pub fn label(kind: &str) -> &'static str {
    match source(kind) {
        "tmdb" => "TMDB",
        "tvmaze" => "TVmaze",
        _ => "Wikidata",
    }
}
fn year(v: &Value) -> i64 {
    s(v).trim_start_matches('+')
        .get(..4)
        .and_then(|x| x.parse().ok())
        .filter(|x| (1870..=2199).contains(x))
        .unwrap_or(0)
}
pub fn first<'a>(values: &[&'a Value]) -> &'a str {
    values
        .iter()
        .map(|x| s(x))
        .find(|x| !x.is_empty())
        .unwrap_or("")
}
pub fn video(kind: &str, item: &Value, season: i64) -> Value {
    let maze = item.get("premiered").is_some();
    let original = first(&[
        &item["original_title"],
        &item["original_name"],
        &item["name"],
        &item["title"],
    ]);
    let title = first(&[
        &item["title"],
        &item["name"],
        &item["original_title"],
        &item["original_name"],
    ]);
    let image = if maze {
        s(&item["image"]["medium"]).to_string()
    } else {
        format!("https://image.tmdb.org/t/p/w342{}", s(&item["poster_path"]))
    };
    let provider = if maze { "tvmaze" } else { "tmdb" };
    json!({"kind":kind,"ref":format!("{provider}:{}",item["id"]),"title":title,"originalTitle":original,"season":season,"image":image,
        "year":year(&item[if maze{"premiered"}else if kind=="movie"{"release_date"}else{"first_air_date"}])})
}
pub fn claims<'a>(item: &'a Value, p: &str) -> impl Iterator<Item = &'a Value> {
    rows(&item["claims"][p])
        .iter()
        .filter(|c| c["rank"] != "deprecated")
        .map(|c| &c["mainsnak"]["datavalue"]["value"])
}
pub fn localized<'a>(item: &'a Value, k: &str) -> &'a str {
    ["zh-cn", "zh-hans", "zh", "en", "ja"]
        .iter()
        .map(|lang| s(&item[k][*lang]["value"]))
        .find(|x| !x.is_empty())
        .unwrap_or("")
}
const FILMS: &[&str] = &[
    "Q11424",
    "Q20650540",
    "Q202866",
    "Q93204",
    "Q506240",
    "Q24862",
    "Q24869",
    "Q17517379",
    "Q917641",
];
const SERIES: &[&str] = &["Q5398426", "Q1259759", "Q581714", "Q526877", "Q63952888"];
fn wikidata_api() -> String {
    #[cfg(debug_assertions)]
    if let Some(port) = crate::config("MYMEDIA_TEST_WIKI_PORT")
        .ok()
        .and_then(|value| value.parse::<u16>().ok())
    {
        return format!("http://127.0.0.1:{port}/wikidata/w/api.php");
    }
    "https://www.wikidata.org/w/api.php".into()
}
pub fn wiki(sources: crate::Sources, query: &str, op: Value) -> Result<Vec<Value>> {
    let aliases = op["op"] == "wiki_series";
    let classes = if aliases { SERIES } else { FILMS }
        .iter()
        .map(|v| format!("P31={v}"))
        .collect::<Vec<_>>()
        .join("|");
    let text = query.replace(['"', '\\'], " ");
    let search = match s(&op["op"]) {
        "wiki_people" => format!("inlabel:\"{text}\" haswbstatement:P31=Q5"),
        "wiki_credits" => format!(
            "haswbstatement:{}={text} haswbstatement:{classes}",
            if op["director"] == true {
                "P57"
            } else {
                "P161"
            }
        ),
        _ => format!("\"{text}\" haswbstatement:{classes}"),
    };
    let data = sources.lookup(
        op,
        client().get(wikidata_api()).query(&[
            ("format", "json"),
            ("action", "query"),
            ("list", "search"),
            ("srsearch", &search),
            ("srnamespace", "0"),
            ("srlimit", "48"),
        ]),
    )?;
    let ids: Vec<_> = rows(&data["query"]["search"])
        .iter()
        .map(|x| s(&x["title"]))
        .filter(|id| matches(r"^Q[1-9]\d{0,11}$", id))
        .take(48)
        .collect();
    let mut out = vec![];
    for group in ids.chunks(12) {
        let data = entities_with_aliases(sources, group, aliases)?;
        for id in group {
            let e = &data["entities"][*id];
            if e["id"] == *id && e["claims"].is_object() {
                out.push(e.clone())
            }
        }
    }
    Ok(out)
}
fn entities(sources: crate::Sources, ids: &[&str]) -> Result<Value> {
    entities_with_aliases(sources, ids, false)
}
fn entities_with_aliases(sources: crate::Sources, ids: &[&str], aliases: bool) -> Result<Value> {
    sources.lookup(
        json!({"op":"wiki_entities","ids":ids,"aliases":aliases}),
        client().get(wikidata_api()).query(&[
            ("format", "json"),
            ("action", "wbgetentities"),
            ("ids", &ids.join("|")),
            (
                "props",
                if aliases {
                    "labels|claims|aliases"
                } else {
                    "labels|claims|descriptions"
                },
            ),
            (
                "languages",
                if aliases {
                    "zh-cn|zh-hans|zh|en|ja|zh-hant|zh-tw|zh-hk"
                } else {
                    "zh-cn|zh-hans|zh|en|ja"
                },
            ),
        ]),
    )
}
pub fn film(item: &Value) -> Option<Value> {
    if !claims(item, "P31").any(|c| FILMS.contains(&s(&c["id"]))) {
        return None;
    }
    let title = localized(item, "labels");
    let original = claims(item, "P1476")
        .map(|v| s(&v["text"]))
        .find(|x| !x.is_empty() && *x != title)
        .or_else(|| item["labels"]["en"]["value"].as_str())
        .unwrap_or(title);
    let year = claims(item, "P577")
        .filter(|v| num(&v["precision"]) >= 9)
        .map(|v| year(&v["time"]))
        .filter(|y| *y > 0)
        .min()
        .unwrap_or(0);
    Some(
        json!({"kind":"movie","ref":format!("wikidata:{}",s(&item["id"])),"title":title,"originalTitle":original,"year":year}),
    )
}
pub fn english(sources: crate::Sources, show: &Value) -> Option<String> {
    let id = s(&show["ref"]).strip_prefix("wikidata:")?;
    let data = entities(sources, &[id]).ok()?;
    let item = &data["entities"][id];
    let v = film(item)?;
    let label = s(&item["labels"]["en"]["value"]);
    (item["id"] == id
        && num(&show["year"]) > 0
        && show["year"] == v["year"]
        && (show["title"] == v["title"]
            || (!s(&show["originalTitle"]).is_empty()
                && show["originalTitle"] == v["originalTitle"]))
        && !label.is_empty())
    .then(|| label.to_owned())
}

fn unique_id<'a>(item: &'a Value, property: &str, pattern: &str) -> Option<&'a str> {
    let mut found = "";
    for value in claims(item, property).filter(|v| !v.is_null()) {
        if !matches(pattern, s(value)) || !found.is_empty() && found != s(value) {
            return None;
        }
        found = s(value)
    }
    Some(found)
}
fn maze_by_imdb(sources: crate::Sources, imdb: &str) -> Result<i64> {
    let req = client()
        .get("https://api.tvmaze.com/lookup/shows")
        .query(&[("imdb", imdb)]);
    if let Some(remote) = sources.metadata {
        return Ok(num(&remote(
            "subscriptions",
            &json!({"op":"maze_lookup","imdb":imdb}),
        )?["id"]));
    }
    let res = send(req).map_err(|_| "TVmaze 暂不可用")?;
    if !res.status().is_redirection() {
        return Err("TVmaze 编号无效");
    }
    res.headers()
        .get("location")
        .and_then(|v| v.to_str().ok())
        .and_then(|v| v.strip_prefix("https://api.tvmaze.com/shows/"))
        .and_then(|x| x.parse().ok())
        .ok_or("TVmaze 编号无效")
}
fn series_aliases(sources: crate::Sources, query: &str, season: i64) -> Result<Vec<Value>> {
    static CC: LazyLock<OpenCC> =
        LazyLock::new(|| OpenCC::from_config(BuiltinConfig::T2s).expect("embedded T2S"));
    let query = CC.convert(query);
    let mut out = vec![];
    let mut lookups = 0;
    for item in wiki(sources, &query, json!({"op":"wiki_series","query":query}))? {
        if !claims(&item, "P31").any(|x| SERIES.contains(&s(&x["id"]))) {
            continue;
        }
        let Some(title) = ["zh-cn", "zh-hans", "zh", "zh-hant", "zh-tw", "zh-hk"]
            .iter()
            .flat_map(|lang| {
                std::iter::once(&item["labels"][*lang]).chain(rows(&item["aliases"][*lang]))
            })
            .map(|v| s(&v["value"]))
            .find(|t| CC.convert(t).to_lowercase() == query.to_lowercase())
        else {
            continue;
        };
        let (Some(maze), Some(imdb)) = (
            unique_id(&item, "P8600", "^[1-9][0-9]{0,11}$"),
            unique_id(&item, "P345", "^tt[0-9]{7,12}$"),
        ) else {
            continue;
        };
        let en = s(&item["labels"]["en"]["value"]);
        let start = ["P580", "P577"]
            .iter()
            .find_map(|k| claims(&item, k).map(|x| year(&x["time"])).find(|n| *n > 0))
            .unwrap_or(0);
        if maze.is_empty() && imdb.is_empty() && (en.is_empty() || start == 0) {
            continue;
        }
        if lookups >= 2 {
            break;
        }
        lookups += 1;
        let candidates = if !maze.is_empty() || !imdb.is_empty() {
            let id = if !maze.is_empty() {
                maze.parse().unwrap_or(0)
            } else {
                maze_by_imdb(sources, imdb).unwrap_or(0)
            };
            if !(1..1_000_000_000_000).contains(&id) {
                continue;
            }
            let Ok(d) = sources.lookup(
                json!({"op":"maze_show","id":id,"seasons":false}),
                client().get(format!("https://api.tvmaze.com/shows/{id}")),
            ) else {
                continue;
            };
            if d["id"] != id {
                continue;
            }
            vec![d]
        } else {
            let d = sources.lookup(
                json!({"op":"maze_shows","query":en}),
                client()
                    .get("https://api.tvmaze.com/search/shows")
                    .query(&[("q", en)]),
            )?;
            rows(&d)
                .iter()
                .map(|x| x["show"].clone())
                .filter(|x| {
                    s(&x["name"]).eq_ignore_ascii_case(en) && year(&x["premiered"]) == start
                })
                .collect()
        };
        let [hit] = candidates.as_slice() else {
            continue;
        };
        let actual = &hit["externals"]["imdb"];
        if !imdb.is_empty() && actual != imdb && (!actual.is_null() || maze.is_empty())
            || start > 0 && !hit["premiered"].is_null() && year(&hit["premiered"]) != start
        {
            continue;
        }
        let mut row = video("series", hit, season);
        row["title"] = json!(title);
        if row["year"] == 0 {
            row["year"] = json!(start)
        }
        out.push(row)
    }
    Ok(out)
}

fn videos(sources: crate::Sources, kind: &str, q: &str, season: i64) -> Result<Vec<Value>> {
    let provider = source(kind);
    let mut list = vec![];
    if let Some(remote) = sources.metadata {
        let d = remote(
            "search",
            &json!({"kind":kind,"query":q,"provider":provider,"language":"zh-CN"}),
        )?;
        if !d["candidates"].is_array()
            || rows(&d["candidates"]).is_empty() && !rows(&d["notes"]).is_empty()
        {
            return Err("暂时无法获取影视资料");
        }
        let valid_id = Regex::new(if provider == "wikidata" {
            r"^Q[1-9][0-9]{0,11}$"
        } else {
            r"^[1-9][0-9]{0,11}$"
        })
        .unwrap();
        for v in rows(&d["candidates"]).iter().take(20) {
            let id = s(&v["id"]);
            if v["provider"] != provider || !valid_id.is_match(id) {
                return Err("元数据服务返回的作品来源或编号不匹配");
            }
            let year = v["year"]
                .as_i64()
                .filter(|n| (1870..=2199).contains(n))
                .unwrap_or(0);
            list.push(json!({
                "kind":kind, "ref":format!("{provider}:{id}"), "title":v["title"],
                "originalTitle":first(&[&v["original_title"],&v["title"]]),
                "season":season, "year":year, "image":s(&v["cover_url"])
            }));
        }
    } else if provider == "wikidata" {
        list = wiki(sources, q, json!({"op":"wiki_movies","query":q}))?
            .iter()
            .filter_map(film)
            .collect();
    } else if provider == "tvmaze" {
        let data = read(
            client()
                .get("https://api.tvmaze.com/search/shows")
                .query(&[("q", q)]),
        )?;
        list = rows(&data)
            .iter()
            .map(|x| video(kind, &x["show"], season))
            .collect();
    } else {
        let data = read(
            tmdb(if kind == "movie" {
                "search/movie"
            } else {
                "search/tv"
            })
            .query(&[("query", q), ("include_adult", "false")]),
        )?;
        list = rows(&data["results"])
            .iter()
            .filter(|r| r["adult"] != true)
            .map(|x| video(kind, x, season))
            .collect();
    }
    if list.is_empty() && provider == "tvmaze" && matches(r"\p{Han}", q) {
        list = series_aliases(sources, q, season)?;
    }
    let mut seen = BTreeSet::new();
    Ok(list
        .iter()
        .filter_map(|x| model::build(x, false, false).ok())
        .filter(|x| seen.insert(s(&x["ref"]).to_string()))
        .map(|v| {
            crate::project(
                &v,
                &[
                    "kind",
                    "title",
                    "originalTitle",
                    "ref",
                    "source",
                    "season",
                    "year",
                    "image",
                    "total",
                    "bgm",
                    "day",
                    "enabled",
                ],
            )
        })
        .collect())
}
pub fn anime(sources: crate::Sources, q: &str, season: &Value) -> Result<Vec<Value>> {
    let now = Utc::now() + Duration::hours(8);
    let current = i64::from(now.year()) * 4 + i64::from(now.month0() / 3);
    let param = if q.is_empty() {
        let key = if season.is_null() {
            current
        } else {
            season.as_i64().ok_or("无效季度")?
        };
        if key.abs_diff(current) > 1 {
            return Err("仅支持上一季、当季和下一季");
        }
        (
            "season",
            format!(
                "{}-{}",
                key / 4,
                ["WINTER", "SPRING", "SUMMER", "FALL"][(key % 4) as usize]
            ),
        )
    } else if let Some(c) =
        Regex::new(r"^(?:https://(?:bgm.tv/subject|anibt.net/anime)/|bgm:)([1-9][0-9]{0,7})/?$")
            .unwrap()
            .captures(q)
    {
        ("bgmId", c[1].to_string())
    } else {
        ("query", q.to_string())
    };
    let data = read(
        client()
            .get("https://anibt.net/api/seasons/anime")
            .query(&[param]),
    );
    let mut out = vec![];
    if let Ok(d) = data
        && d["ok"] == true
    {
        for r in rows(&d["data"]["byWeekday"])
            .iter()
            .flat_map(|g| rows(&g["animes"]))
        {
            let t = &r["title"];
            let title = first(&[&t["chinese"], &t["primary"], &t["japanese"]]);
            let bgm = num(&r["bgmId"]);
            if r["kind"] == "MOVIE"
                || q.is_empty() && r["kind"] != "TV"
                || bgm <= 0
                || title.is_empty()
            {
                continue;
            }
            let mut v = json!({"kind":"anime","bgm":bgm,"title":title,"originalTitle":first(&[&t["japanese"],&t["primary"],&t["chinese"]]),"day":if r["weekday"]==0{7}else{num(&r["weekday"])},"total":num(&r["episodes"]),"rating":r["rating"],"image":s(&r["cover"]),"date":s(&r["premiereDate"])});
            if let Some(n) = r["rssReleaseCount"].as_u64() {
                v["resourceStatus"] = json!(if n == 0 {
                    "暂无资源".to_string()
                } else {
                    format!("{n} 条资源")
                })
            }
            if r["scheduleStatus"] == "scheduled"
                && let Some(t) = DateTime::from_timestamp(num(&r["airingAt"]), 0)
            {
                v["airTime"] = json!((t + Duration::hours(8)).format("%H:%M").to_string())
            }
            out.push(v)
        }
        if !out.is_empty() || !season.is_null() {
            return Ok(out);
        }
    }
    if q.is_empty() && !season.is_null() {
        return Err("该季度新番暂时不可用，请稍后重试");
    }
    bangumi(sources, q)
}
pub fn bangumi(sources: crate::Sources, q: &str) -> Result<Vec<Value>> {
    let mut out = vec![];
    let d = if q.is_empty() {
        sources.lookup(
            json!({"op":"bangumi_calendar"}),
            client().get("https://api.bgm.tv/calendar"),
        )?
    } else {
        let mut url = reqwest::Url::parse("https://api.bgm.tv/search/subject/").unwrap();
        url.path_segments_mut().unwrap().pop_if_empty().push(q);
        sources.lookup(
            json!({"op":"bangumi_search","query":q}),
            client().get(url).query(&[("type", "2")]),
        )?
    };
    for r in rows(&d["list"])
        .iter()
        .chain(rows(&d).iter().flat_map(|x| rows(&x["items"])))
        .filter(|r| r["type"] == 2)
    {
        out.push(json!({"kind":"anime","title":first(&[&r["name_cn"],&r["name"]]),"originalTitle":r["name"],"bgm":r["id"],"day":num(&r["air_weekday"]),"total":num(&r["eps_count"]),"feeds":[{"url":model::feed(num(&r["id"])),"offset":0}],"poster":s(&r["images"]["large"]).replace("http://","https://"),"image":s(&r["images"]["common"]).replace("http://","https://"),"date":s(&r["air_date"]),"rating":r["rating"]["score"]}))
    }
    Ok(out)
}
pub fn decimal_series(query: &str) -> Option<String> {
    let text = query.nfkc().collect::<String>();
    let prefix = text.split_once('.')?;
    let digits = prefix.1.bytes().take_while(u8::is_ascii_digit).count();
    let rest = &prefix.1[digits..];
    if !(1..=4).contains(&prefix.0.len())
        || !prefix.0.bytes().all(|b| b.is_ascii_digit())
        || !(1..=3).contains(&digits)
        || rest.starts_with('.')
        || !matches(r"\p{Han}", rest)
    {
        return None;
    }
    Some(text[..prefix.0.len() + 1 + digits].to_owned())
}

/// Resolve an original title before acquiring the state writer. Do not use
/// search result order to decide between remakes or different media types.
pub fn original(sources: crate::Sources, input: &Value) -> Result<Value> {
    resolve_original(input, &|query| {
        // The metadata gateway exposes original Bangumi titles directly.
        // Calendar enrichment and title translation are unnecessary here.
        if query["kind"] == "anime" && sources.metadata.is_some() {
            return bangumi(sources, s(&query["q"])).map(Value::Array);
        }
        discover(sources, query)
    })
}

fn resolve_original(input: &Value, search: &dyn Fn(&Value) -> Result<Value>) -> Result<Value> {
    let title = s(&input["originalTitle"]).trim();
    if title.is_empty() || title.chars().count() > 120 || title.chars().any(char::is_control) {
        return Err("请输入作品原名");
    }
    let kinds = match input["kind"].as_str() {
        None if input["kind"].is_null() => vec!["movie", "series", "anime"],
        Some(kind @ ("movie" | "series" | "anime")) => vec![kind],
        _ => return Err("暂不支持该媒体类型"),
    };
    if !input["year"].is_null() && !(1870..=2199).contains(&num(&input["year"])) {
        return Err("请核对发行年份");
    }
    if !input["season"].is_null() && !(1..=999).contains(&num(&input["season"])) {
        return Err("请核对季号");
    }
    let canonical = |name: &str| {
        name.nfkc()
            .collect::<String>()
            .split_whitespace()
            .collect::<Vec<_>>()
            .join(" ")
            .to_lowercase()
    };
    let wanted = canonical(title);
    let mut found = BTreeMap::new();
    let mut failed = None;
    for kind in kinds {
        if !input["season"].is_null() && kind != "series" {
            continue;
        }
        let query = json!({"kind":kind,"q":title,"season":input["season"]});
        let matches = match search(&query) {
            Ok(value) => value,
            Err(reason) => {
                failed = Some(reason);
                continue;
            }
        };
        for row in rows(&matches) {
            if row["kind"] != kind
                || canonical(first(&[&row["originalTitle"], &row["title"]])) != wanted
            {
                continue;
            }
            if !input["year"].is_null()
                && input["year"] != row["year"]
                && !s(&row["date"]).starts_with(&input["year"].to_string())
            {
                continue;
            }
            let id = if kind == "anime" {
                row["bgm"].to_string()
            } else {
                s(&row["ref"]).to_owned()
            };
            found.entry((kind, id)).or_insert_with(|| row.clone());
        }
    }
    match found.len() {
        0 => Err(failed.unwrap_or("找不到原名匹配的作品")),
        1 => Ok(found.into_values().next().unwrap()),
        _ => Err("有多部作品使用该原名，请提供类型或年份"),
    }
}

pub fn discover(sources: crate::Sources, b: &Value) -> Result<Value> {
    discover_with_calendar(sources, b, &crate::anime::weekly)
}

pub fn discover_with_calendar(
    sources: crate::Sources,
    b: &Value,
    weekly: &dyn Fn() -> Vec<Value>,
) -> Result<Value> {
    let kind = s(&b["kind"]);
    let q = s(&b["q"]).trim();
    if q.chars().count() > 120 || q.chars().any(char::is_control) {
        return Err("搜索关键词不能超过 120 个字符");
    }
    let season = b["season"].as_i64().unwrap_or(1);
    if kind == "series"
        && (!(1..=999).contains(&season) || !b["season"].is_null() && !b["season"].is_i64())
    {
        return Err("请输入 1 至 999 的季号");
    }
    match kind {
        "" => return Err("请选择媒体类型"),
        "av" => return Err("旧订阅已保留待迁移，请按电影名称重新搜索"),
        "movie" | "series" | "anime" => {}
        _ => return Err("暂不支持该媒体类型"),
    }
    #[cfg(any(test, feature = "fixtures"))]
    if crate::tests::fixture() {
        return Ok(crate::tests::discover(kind, q, season));
    }
    let mut names = vec![q.to_string()];
    let stripped = terms(q);
    if !stripped.is_empty() && stripped != q && !q.contains(':') {
        names.push(stripped)
    }
    for name in names {
        let result = if kind == "anime" {
            let now = Utc::now() + Duration::hours(8);
            let current = i64::from(now.year()) * 4 + i64::from(now.month0() / 3);
            let mut entries =
                if name.is_empty() && (b["season"].is_null() || b["season"] == current) {
                    crate::anime::calendar(sources, current, &b["season"], weekly())?
                } else {
                    anime(sources, &name, &b["season"])?
                };
            crate::anime::localize(sources, &mut entries);
            entries
        } else if name.is_empty() {
            vec![]
        } else {
            videos(sources, kind, &name, season)?
        };
        if !result.is_empty() {
            return Ok(json!(result));
        }
    }
    if kind == "series"
        && source(kind) == "tvmaze"
        && let Some(title) = decimal_series(q)
    {
        let mut candidates = videos(sources, kind, &title, season)?;
        candidates.retain(|row| row["title"] == title || row["originalTitle"] == title);
        return Ok(json!(candidates));
    }
    Ok(json!([]))
}
pub fn maze_show(sources: crate::Sources, id: i64) -> Result<Value> {
    let v = sources.lookup(
        json!({"op":"maze_show","id":id,"seasons":true}),
        client().get(format!("https://api.tvmaze.com/shows/{id}?embed=seasons")),
    )?;
    if v["id"] != id {
        return Err("TVmaze 剧集编号不匹配");
    }
    Ok(v)
}
pub fn season(sources: crate::Sources, show: &Value) -> Result<(i64, BTreeSet<i64>)> {
    #[cfg(any(test, feature = "fixtures"))]
    if crate::tests::fixture() {
        return Ok((3, BTreeSet::from([1, 2])));
    }
    episodes(sources, show, &mut BTreeMap::new())
}
pub fn episode_names(sources: crate::Sources, show: &Value) -> Result<BTreeMap<i64, String>> {
    let mut names = BTreeMap::new();
    let (_, aired) = episodes(sources, show, &mut names)?;
    names.retain(|n, _| aired.contains(n));
    Ok(names)
}
fn episodes(
    sources: crate::Sources,
    show: &Value,
    names: &mut BTreeMap<i64, String>,
) -> Result<(i64, BTreeSet<i64>)> {
    let err = "无法核实该季已播集数，稍后再试";
    let (provider, id) = s(&show["ref"]).split_once(':').ok_or(err)?;
    let id = id.parse::<i64>().map_err(|_| err)?;
    let sn = num(&show["season"]);
    let movie_db = provider == "tmdb";
    let (episodes, expected, closed) = if movie_db {
        let path = format!("season/{sn}");
        let d = sources.lookup(
            json!({"op":"tmdb_season","id":id,"season":sn,"detail":false}),
            tmdb(&format!("tv/{id}")).query(&[("append_to_response", &path)]),
        )?;
        if d["id"] != id {
            return Err(err);
        }
        let Some(s) = rows(&d["seasons"])
            .iter()
            .find(|x| x["season_number"] == sn)
        else {
            return Ok((0, BTreeSet::new()));
        };
        let detail = if d[&path].is_object() {
            d[&path].clone()
        } else {
            sources.lookup(
                json!({"op":"tmdb_season","id":id,"season":sn,"detail":true}),
                tmdb(&format!("tv/{id}/{path}")),
            )?
        };
        if detail["season_number"] != sn || !s["id"].is_null() && detail["id"] != s["id"] {
            return Err(err);
        }
        (
            detail["episodes"].clone(),
            num(&s["episode_count"]),
            d["status"] == "Ended" || d["status"] == "Canceled",
        )
    } else {
        let d = maze_show(sources, id)?;
        let Some(item) = rows(&d["_embedded"]["seasons"])
            .iter()
            .find(|x| x["number"] == sn)
        else {
            return Ok((0, BTreeSet::new()));
        };
        let uid = item["id"].as_u64().ok_or(err)?;
        (
            sources.lookup(
                json!({"op":"maze_episodes","id":uid}),
                client().get(format!("https://api.tvmaze.com/seasons/{uid}/episodes")),
            )?,
            num(&item["episodeOrder"]),
            d["status"] == "Ended"
                || model::date(&item["endDate"]).is_some_and(|x| x <= Utc::now().date_naive()),
        )
    };
    let mut aired = BTreeSet::new();
    let mut all = BTreeSet::new();
    let mut finale = 0;
    for ep in episodes.as_array().ok_or(err)? {
        if ep[if movie_db { "season_number" } else { "season" }] != sn
            || ep["show_id"].is_number() && ep["show_id"] != id
            || (!movie_db && ep["type"] != "regular")
            || ep["episode_type"] == "special"
        {
            continue;
        }
        let n = num(&ep[if movie_db { "episode_number" } else { "number" }]);
        if !(1..=5000).contains(&n) || !all.insert(n) {
            return Err(err);
        }
        if ep["episode_type"] == "finale" {
            finale = n
        }
        let on = if ep["airstamp"].is_string() {
            DateTime::parse_from_rfc3339(s(&ep["airstamp"])).is_ok_and(|d| d <= Utc::now())
        } else {
            model::date(&ep[if movie_db { "air_date" } else { "airdate" }])
                .is_some_and(|d| d <= (Utc::now() + Duration::hours(8)).date_naive())
        };
        if on {
            aired.insert(n);
            names.insert(n, s(&ep["name"]).to_owned());
        }
    }
    let last = *all.last().unwrap_or(&0);
    let total = if all.len() as i64 == last
        && (closed || last == finale)
        && (expected == 0 || last == expected)
    {
        last
    } else {
        0
    };
    Ok((total, aired))
}

pub fn seasons(sources: crate::Sources, reference: &str) -> Result<Vec<i64>> {
    if !matches(r"^(tmdb|tvmaze):[1-9][0-9]{0,11}$", reference) {
        return Err("无效的剧集编号");
    }
    #[cfg(any(test, feature = "fixtures"))]
    if crate::tests::fixture() {
        return Ok(vec![1, 2]);
    }
    let (provider, id) = reference.split_once(':').unwrap();
    let id = id.parse::<i64>().unwrap();
    let tm = provider == "tmdb";
    let d = if tm {
        sources.lookup(
            json!({"op":"tmdb_season","id":id,"season":1,"detail":false}),
            tmdb(&format!("tv/{id}")).query(&[("append_to_response", "season/1")]),
        )?
    } else {
        maze_show(sources, id)?
    };
    if d["id"] != id {
        return Err("剧集编号不匹配");
    }
    let mut numbers = BTreeSet::new();
    let mut ids = BTreeSet::new();
    let err = "季号无效或重复";
    for v in (if tm {
        &d["seasons"]
    } else {
        &d["_embedded"]["seasons"]
    })
    .as_array()
    .ok_or(err)?
    {
        let n = v[if tm { "season_number" } else { "number" }]
            .as_i64()
            .ok_or(err)?;
        if !(0..=999).contains(&n)
            || !numbers.insert(n)
            || !v["id"].is_null() && (num(&v["id"]) <= 0 || !ids.insert(num(&v["id"])))
        {
            return Err(err);
        }
    }
    numbers.remove(&0);
    Ok(numbers.into_iter().collect())
}

#[cfg(any(test, feature = "fixtures"))]
#[path = "../tests/unit/catalog/tests.rs"]
pub mod tests;
