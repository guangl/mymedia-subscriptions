use crate::{Result, entries, id, merge, num, project, remove, rows, s};
use chrono::{Duration, NaiveDate, Utc};
use regex::Regex;
use reqwest::Url;
use serde_json::{Value, json};
use unicode_normalization::UnicodeNormalization;

pub const PERSONAL: &str = "https://anibt.net/rss/subscriptions.xml";
pub const RULES: &[&str] = &[
    "include", "exclude", "prefer", "limit", "wait", "groups", "ceiling",
];
pub fn feed(bgm: i64) -> String {
    format!("https://anibt.net/rss/anime.xml?bgmId={bgm}")
}
pub fn matches(pattern: &str, text: &str) -> bool {
    Regex::new(pattern).is_ok_and(|r| r.is_match(text))
}
pub fn date(v: &Value) -> Option<NaiveDate> {
    s(v).parse().ok().filter(|_: &NaiveDate| s(v).len() == 10)
}
pub fn upcoming(v: &Value) -> bool {
    date(v).is_some_and(|d| d > (Utc::now() + Duration::hours(9)).date_naive())
}

pub fn code(raw: &str) -> Result<String> {
    let t = raw
        .nfkc()
        .collect::<String>()
        .trim()
        .to_ascii_uppercase()
        .replace(['–', '—', '−', '_'], "-");
    let err = "请输入一个完整有效的番号";
    if t.len() > 96 {
        return Err(err);
    }
    for (pattern, prefix) in [
        (r"^FC2[ .-]*(?:PPV[ .-]*)?([0-9]{3,10})$", "FC2-PPV-"),
        (r"^(?:TOKYO[ .-]*HOT[ .-]*)?N[ .-]*([0-9]{4,6})$", "N"),
    ] {
        if let Some(c) = Regex::new(pattern).unwrap().captures(&t) {
            return Ok(format!("{prefix}{}", &c[1]));
        }
    }
    if let Some(c)=Regex::new(r"^(HEYDOUGA|1PONDO|CARIB(?:BEANCOM)?|CARIBPR|10MUSUME|PACOPACOMAMA)[ .-]*([0-9]{4,6})[ .-]([0-9]{2,6})$").unwrap().captures(&t){
        let maker=c[1].replace("CARIBBEANCOM","CARIB");
        if maker=="HEYDOUGA" && c[2].len()==4 && c[3].len()>=3 ||maker!="HEYDOUGA"&&c[2].len()==6&&c[3].len()<=4&&matches!(c[2][..2].parse::<u8>(),Ok(1..=12))&&matches!(c[2][2..4].parse::<u8>(),Ok(1..=31)){
            return Ok(format!("{maker}-{}-{}",&c[2],&c[3]))
        }
    }
    let re =
        Regex::new(r"^([0-9]{3}[A-Z]{2,8}|MY[ .-]*WIFE|[A-Z]{2,8})[ .-]*([0-9]{3,10})$").unwrap();
    let c = re.captures(&t).ok_or(err)?;
    let p = c[1].replace([' ', '.', '-'], "");
    let special = matches!(
        p.as_str(),
        "MYWIFE" | "HEYZO" | "RJ" | "VJ" | "BJ" | "MD" | "MDX" | "MDS"
    );
    if matches!(
        p.as_str(),
        "HEVC"
            | "AVC"
            | "AAC"
            | "WEB"
            | "HD"
            | "DVD"
            | "TMDB"
            | "DTS"
            | "HDR"
            | "XVID"
            | "MPEG"
            | "HVC"
    ) || !special
        && (c[2].len() > 6 || c[2].len() == 4 && matches!(c[2].parse::<u32>(), Ok(1900..=2039)))
    {
        return Err(err);
    }
    Ok(format!("{p}-{}", &c[2]))
}
pub fn name(show: &Value) -> String {
    let title = s(&show["title"]);
    if show["kind"] == "anime" {
        let clean = Regex::new(r"(?i)(?:\s*[（(]\d{4}[）)]|\s*[［\[]tmdbid[=＝]\d+[］\]])+$")
            .unwrap()
            .replace(title, "");
        return if clean.is_empty() {
            title.into()
        } else {
            clean.into_owned()
        };
    }
    let text = title
        .nfkc()
        .map(|ch| {
            if ch.is_control() || "/\\:?*\"<>|".contains(ch) {
                ' '
            } else {
                ch
            }
        })
        .collect::<String>();
    let mut base = text
        .split_whitespace()
        .collect::<Vec<_>>()
        .join(" ")
        .trim_matches(['.', ' '])
        .to_string();
    if !base.is_empty() && num(&show["year"]) > 0 {
        base.push_str(&format!(" ({})", show["year"]))
    }
    base
}
pub fn normalize_feeds(v: &mut Value) -> Result<()> {
    let feeds = v["feeds"]
        .as_array_mut()
        .filter(|a| (1..=10).contains(&a.len()))
        .ok_or("请填写 HTTPS RSS 地址")?;
    for f in feeds {
        let mut u = Url::parse(s(&f["url"])).map_err(|_| "请填写 HTTPS RSS 地址")?;
        if u.scheme() != "https" || !u.username().is_empty() || u.password().is_some() {
            return Err("请填写 HTTPS RSS 地址");
        }
        let host = u.host_str().ok_or("请填写 HTTPS RSS 地址")?;
        if host == "anibt.net"
            && u.path() == "/rss/anime.xml"
            && u.query_pairs()
                .any(|(k, v)| k == "bgmId" && v.parse::<u64>().is_ok())
        {
            let keep: Vec<_> = u
                .query_pairs()
                .filter(|(k, _)| {
                    !matches!(k.to_ascii_lowercase().as_str(), "groupslug" | "groupid")
                })
                .map(|(k, v)| (k.into_owned(), v.into_owned()))
                .collect();
            u.query_pairs_mut().clear().extend_pairs(keep);
        }
        if !f["offset"].is_null() && !f["offset"].is_i64() {
            return Err("无效的集数偏移");
        }
        *f = json!({"url":u.as_str(),"offset":num(&f["offset"])});
    }
    Ok(())
}
pub fn validate(v: &Value) -> Result<()> {
    let title = s(&v["title"]);
    if title.trim() != title
        || title.starts_with('.')
        || title.chars().any(char::is_control)
        || !(1..=200).contains(&title.chars().count())
        || name(v).is_empty()
        || matches!(name(v).as_str(), "." | "..")
        || !(1..=999).contains(&num(&v["season"]))
        || !(0..=5000).contains(&num(&v["total"]))
        || !v["enabled"].is_boolean()
        || !v["skip"].is_array()
    {
        return Err("无效的订阅");
    }
    let reference = s(&v["ref"]);
    match s(&v["kind"]) {
        "anime" => {
            if title.contains(['/', '\\'])
                || !(0..=7).contains(&num(&v["day"]))
                || !(1..=5000).contains(&num(&v["start"]))
                || !(0..=5000).contains(&num(&v["end"]))
                || !(0..=720).contains(&num(&v["wait"]))
                || !(0..=4320).contains(&num(&v["ceiling"]))
                || num(&v["limit"]) < 0
            {
                return Err("无效的番剧订阅");
            }
            for field in ["include", "exclude", "prefer"] {
                for p in v[field].as_array().ok_or("无效规则")? {
                    Regex::new(pattern(p.as_str().ok_or("无效规则")?))
                        .map_err(|_| "无效的正则表达式")?;
                }
            }
            return Ok(());
        }
        "av" if reference == format!("av:{}", code(title)?) => {}
        "movie" if matches(r"^(tmdb:|wikidata:Q)[1-9][0-9]{0,11}$", reference) => {}
        "series" if matches(r"^(tmdb:|tvmaze:)[1-9][0-9]{0,11}$", reference) => {}
        _ => return Err("无效的影视订阅，请重新搜索"),
    }
    if !matches!(num(&v["year"]), 0 | 1870..=2199)
        || name(v).len() > 193
        || rows(&v["skip"])
            .iter()
            .any(|x| !matches!(x.as_i64(), Some(1..=5000)))
    {
        return Err("无效的影视订阅，请重新搜索");
    }
    Ok(())
}
pub fn pattern(p: &str) -> &str {
    p.strip_prefix("{{")
        .and_then(|x| x.split_once("}}:"))
        .map_or(p, |(_, p)| p)
}
fn season(title: &str) -> i64 {
    Regex::new(r"(?i)第\s*([一二三四五六七八九十]|\d{1,2})\s*季|\bSeason\s+(\d{1,2})\b")
        .unwrap()
        .captures(title)
        .and_then(|c| c.get(1).or_else(|| c.get(2)))
        .map(|m| {
            m.as_str().parse().unwrap_or_else(|_| {
                "零一二三四五六七八九十"
                    .chars()
                    .position(|x| m.as_str().contains(x))
                    .unwrap_or(1) as i64
            })
        })
        .unwrap_or(1)
        .max(1)
}
pub fn build(row: &Value, backup: bool, private: bool) -> Result<Value> {
    let kind = row.get("kind").and_then(Value::as_str).unwrap_or("anime");
    let title = s(&row["title"]).trim();
    let mut v = json!({"kind":kind,"title":title,"originalTitle":"","season":1,"day":0,"bgm":0,"total":0,"enabled":true,"updated":0,"image":"","notify":true,"skip":[]});
    if kind == "anime" {
        merge(
            &mut v,
            json!({"automatic":false,"start":1,"end":0,"include":[],"exclude":["720[Pp]",r"\d-\d","合集","特别篇","1280x720","1920x720"],"prefer":["CHS|简","内封","HEVC|265","MKV"],"upgrade":false,"renew":false,"wait":0,"limit":0,"locked":[],"groups":[],"ceiling":0,"corrections":{},"feeds":[]}),
        );
        if backup {
            for (k, x) in entries(row) {
                if v.get(k).is_some() {
                    v[k] = x.clone()
                }
            }
        } else {
            let bgm = num(&row["bgm"]);
            if bgm <= 0 || row["kind"] != "anime" {
                return Err("请选择要订阅的作品");
            }
            merge(
                &mut v,
                project(row, &["bgm", "image", "day", "total", "originalTitle"]),
            );
            merge(
                &mut v,
                json!({"title":title.replace('/',"／").replace('\\',"＼"),"automatic":true,"season":season(title),"feeds":[{"url":feed(bgm)}]}),
            )
        }
        normalize_feeds(&mut v)?;
    } else {
        v["year"] = json!(0);
        merge(
            &mut v,
            project(row, &["ref", "originalTitle", "image", "year", "season"]),
        );
        if backup {
            merge(
                &mut v,
                project(row, &["enabled", "skip", "notify", "updated", "total"]),
            )
        }
        if kind != "series" {
            v["season"] = json!(1);
            v["total"] = json!(1)
        }
        v["source"] = json!(match s(&v["ref"]).split(':').next() {
            Some("tmdb") => "TMDB",
            Some("tvmaze") => "TVmaze",
            Some("wikidata") => "Wikidata",
            _ => "JavDB / JavBus",
        });
        if !matches(
            r"^https://(?:image\.tmdb\.org/t/p/w342/[\w-]+|static\.tvmaze\.com/uploads/images/medium_portrait/\d+/\d+)\.(?:jpg|png|webp)$",
            s(&v["image"]),
        ) {
            v["image"] = json!("")
        }
        if kind == "av" {
            if !private {
                return Err("旧订阅已保留待迁移，请按电影名称重新搜索");
            }
            merge(
                &mut v,
                json!({"title":code(title)?,"image":"","originalTitle":"","year":0,"notify":false}),
            );
            if date(&row["releaseDate"]).is_some() {
                v["releaseDate"] = row["releaseDate"].clone()
            }
        }
    }
    for field in [
        "total", "season", "bgm", "day", "year", "start", "end", "limit", "wait", "ceiling",
    ] {
        if v.get(field).is_some() && !v[field].is_i64() {
            return Err("无效的订阅参数");
        }
    }
    validate(&v)?;
    Ok(v)
}
pub fn migrate(row: &Value, exclude: &Value, private: bool) -> Result<Value> {
    if row.get("feeds").is_some() || matches!(s(&row["kind"]), "movie" | "series" | "av") {
        return build(row, true, private);
    }
    let mut v = project(row, &["title", "season", "image", "exclude"]);
    let mut feeds = vec![project(row, &["url", "offset"])];
    feeds.extend_from_slice(rows(&row["standbyRssList"]));
    let bgm = Regex::new(r"/subject/(\d+)")
        .unwrap()
        .captures(s(&row["bgmUrl"]))
        .and_then(|c| c[1].parse::<i64>().ok())
        .unwrap_or_default();
    let day = "一二三四五六日"
        .chars()
        .position(|d| s(&row["weekLabel"]) == format!("星期{d}"))
        .map_or(0, |n| n + 1);
    merge(
        &mut v,
        json!({"feeds":feeds,"bgm":bgm,"enabled":row["enable"],"day":day,"updated":num(&row["lastDownloadTime"]) as f64/1000.0,"total":num(&row["totalEpisodeNumber"]),"notify":row["message"]!=false,"skip":rows(&row["notDownload"]),"include":rows(&row["match"]),"start":if row["downloadNew"]==true{num(&row["currentEpisodeNumber"]).saturating_add(1)}else{1}}),
    );
    let mut excluded = rows(&v["exclude"]).to_vec();
    remove(&mut v, "exclude");
    let mut show = build(&v, true, private)?;
    if row["globalExclude"] == true {
        for x in rows(if exclude.is_null() {
            &show["exclude"]
        } else {
            exclude
        }) {
            if !excluded.contains(x) {
                excluded.push(x.clone())
            }
        }
    }
    show["exclude"] = json!(excluded);
    validate(&show)?;
    Ok(show)
}
pub fn active(j: &Value) -> bool {
    !matches!(s(&j["state"]), "取消" | "完成")
}
pub fn busy(st: &Value, key: &str) -> Vec<i64> {
    entries(&st["jobs"])
        .filter(|(_, j)| j["key"] == key && active(j))
        .flat_map(|(_, j)| {
            if j["_pack"].is_object() {
                rows(&j["_episodes"]).iter().map(num).collect::<Vec<_>>()
            } else {
                vec![num(&j["n"])]
            }
        })
        .collect()
}
pub fn insert(st: &mut Value, key: &str, v: Value) -> Result<String> {
    let old = &st["shows"][key];
    if !key.is_empty() {
        if old.is_null() {
            return Err("订阅不存在");
        }
        if v["kind"] != "anime" || old["kind"] != "anime" {
            return Err("请通过暂停或取消管理影视订阅");
        }
        if ["title", "season", "bgm"].iter().any(|k| old[*k] != v[*k])
            && (!busy(st, key).is_empty() || !st["history"][key].is_null())
        {
            return Err("已有任务，请新建订阅");
        }
    }
    for (k, x) in entries(&st["shows"]) {
        if k == key || x["kind"] != v["kind"] {
            continue;
        }
        if v["kind"] == "anime" && key.is_empty() && num(&v["bgm"]) > 0 && x["bgm"] == v["bgm"] {
            return Err("该作品已订阅");
        }
        if x["season"] == v["season"]
            && (name(x).to_lowercase() == name(&v).to_lowercase()
                || v["kind"] != "anime" && x["ref"] == v["ref"])
        {
            return Err("订阅已存在");
        }
    }
    let key = if key.is_empty() {
        id()
    } else {
        key.to_string()
    };
    if old["title"] == v["title"] && old["season"] == v["season"] {
        merge(
            &mut st["status"][&key],
            json!({"at":0,"decisions":[],"errors":[],"finished":false}),
        );
    } else {
        remove(&mut st["status"], &key)
    }
    remove(&mut st["seen"], &key);
    st["shows"][&key] = v;
    Ok(key)
}

#[cfg(test)]
#[path = "../tests/unit/model/tests.rs"]
mod tests;
