//! Public Archive items are submitted stopped. Selection binds the receipt,
//! catalogue path, byte length and digest before any file can be published.
use crate::{
    Result, catalog, delivery,
    downloads::{self, Qb},
    entries,
    model::matches,
    network::{bytes, client, fetch, read},
    num, releases, rows, s, var,
};
use rustix::fs::statvfs;
use serde_json::{Value, json};
use sha1::{Digest, Sha1};
use std::{
    collections::{BTreeMap, BTreeSet},
    fs::File,
    io::Read,
    path::Path,
};
use unicode_normalization::UnicodeNormalization;

#[cfg(test)]
#[path = "../tests/unit/archive/tests.rs"]
pub(crate) mod tests;

const INVALID: &str = "无法核实公开档案";
fn public(x: &Value) -> bool {
    x.is_object()
        && ["is_dark", "access-restricted-item", "noindex", "private"]
            .iter()
            .all(|k| x[*k].is_null() || x[*k] == false || x[*k] == "false" || x[*k] == "0")
}
fn key_ok(k: &str) -> bool {
    matches(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,99}$", k) && !k.contains("..")
}
fn link(k: &str) -> String {
    format!("https://archive.org/download/{k}/{k}_archive.torrent")
}
fn root(j: &Value) -> Result<&str> {
    let url = s(&j["url"]);
    let k = url.split('/').nth(4).ok_or(INVALID)?;
    if key_ok(k) && link(k) == url {
        Ok(k)
    } else {
        Err(INVALID)
    }
}
fn integer(v: &Value) -> i64 {
    s(v).parse().unwrap_or_else(|_| num(v))
}
fn metadata(k: &str) -> Result<Value> {
    if !key_ok(k) {
        return Err(INVALID);
    }
    let data = read(client().get(format!("https://archive.org/metadata/{k}")))?;
    let m = &data["metadata"];
    if public(&data)
        && public(m)
        && m["identifier"] == k
        && m["mediatype"] == "movies"
        && (1..=1500).contains(&rows(&data["files"]).len())
    {
        Ok(data)
    } else {
        Err(INVALID)
    }
}
fn same(show: &Value, x: &Value) -> bool {
    let Some((provider, id)) = s(&show["ref"]).split_once(':') else {
        return false;
    };
    entries(x).all(|(k, v)| {
        k.replace(['_', '-'], "").to_lowercase() != format!("{provider}id")
            || v.to_string().trim_matches('"').eq_ignore_ascii_case(id)
    })
}
fn episode(show: &Value, title: &str) -> Option<i64> {
    if show["kind"] == "movie"
        && ["title", "originalTitle", "_english"].iter().any(|k| {
            !title.is_empty()
                && catalog::terms(title).to_lowercase()
                    == catalog::terms(s(&show[*k])).to_lowercase()
        })
    {
        return Some(1);
    }
    releases::number(show, title)
}
fn disc_title(show: &Value, title: &str) -> bool {
    if var("VIDEO_DVD_EPISODES") != "1"
        || show["kind"] != "series"
        || show["season"] != 1
        || !matches(r"(?i)\bdvd\b", title)
    {
        return false;
    }
    let label = catalog::terms(title).to_lowercase();
    let label = label.strip_suffix(" dvd").unwrap_or_default();
    !label.is_empty()
        && ["title", "originalTitle", "_english"]
            .iter()
            .any(|k| catalog::terms(s(&show[*k])).to_lowercase() == label)
}
fn disc_path(j: &Value, p: &Path) -> bool {
    j["_disc"] == true
        && j["kind"] == "series"
        && delivery::ext(p) == "iso"
        && var("VIDEO_DVD_EPISODES") == "1"
        && (1..=9 << 30).contains(&num(&j["_file"]["size"]))
}
fn item(show: &Value, doc: &Value, data: &Value) -> Option<Value> {
    let meta = &data["metadata"];
    let k = s(&meta["identifier"]);
    let year = num(&show["year"]);
    let disc = disc_title(show, s(&doc["title"])) && disc_title(show, s(&meta["title"]));
    let n = if disc {
        show["_discTarget"].as_i64()?
    } else {
        episode(show, s(&doc["title"]))?
    };
    if year == 0
        || !key_ok(k)
        || doc["identifier"] != k
        || !public(doc)
        || !same(show, doc)
        || !same(show, meta)
        || integer(&doc["year"]) != year
        || s(&meta["date"]).get(..4)?.parse::<i64>().ok()? != year
        || !disc && episode(show, s(&meta["title"])) != Some(n)
    {
        return None;
    }
    let files = rows(&data["files"]);
    if !files.iter().any(|r| {
        r["name"] == format!("{k}_archive.torrent")
            && r["format"] == "Archive BitTorrent"
            && public(r)
    }) {
        return None;
    }
    let media = files
        .iter()
        .filter(|r| {
            let path = Path::new(s(&r["name"]));
            delivery::video(path)
                || matches!(
                    delivery::ext(path).as_str(),
                    "iso" | "vob" | "wmv" | "mpg" | "mpeg" | "flv" | "m2ts"
                )
        })
        .collect::<Vec<_>>();
    let originals = media
        .iter()
        .filter(|r| r["source"] == "original")
        .collect::<Vec<_>>();
    let [origin] = originals.as_slice() else {
        return None;
    };
    let mut best = None;
    for r in media.iter() {
        let name = s(&r["name"]);
        let path = Path::new(name);
        if !same(show, r)
            || !public(r)
            || name.starts_with('.')
            || name.len() > 245
            || name.contains(['/', '\\', ':'])
            || name.chars().any(char::is_control)
            || !disc && episode(show, &delivery::stem(path)) != Some(n)
            || r["source"] != "original"
                && (r["source"] != "derivative" || r["original"] != origin["name"])
        {
            return None;
        }
        let height = integer(&r["height"]);
        let size = integer(&r["size"]);
        let seconds = s(&r["length"])
            .parse::<f64>()
            .unwrap_or_else(|_| r["length"].as_f64().unwrap_or_default());
        if disc {
            let sha1 = downloads::digest(s(&r["sha1"]))?;
            if media.len() != 1
                || r["format"] != "ISO Image"
                || delivery::ext(path) != "iso"
                || !(1..=9 << 30).contains(&size)
                || !disc_title(show, &format!("{} DVD", delivery::stem(path)))
            {
                return None;
            }
            return Some(
                json!({"title":doc["title"],"url":link(k),"size":size,"score":0,"n":n,"_disc":true,"_file":{"path":format!("{k}/{name}"),"size":size,"sha1":sha1}}),
            );
        }
        if !delivery::video(path)
            || !(1..1_000_000_000_000).contains(&size)
            || !(96..=4320).contains(&height)
            || !(60.0..=21600.).contains(&seconds)
        {
            continue;
        }
        let Some(sha1) = downloads::digest(s(&r["sha1"])) else {
            continue;
        };
        if best
            .as_ref()
            .is_some_and(|v: &Value| num(&v["score"]) >= height * 100)
        {
            continue;
        }
        best = Some(
            json!({"title":doc["title"],"url":link(k),"size":size,"score":height*100,"n":n,"_file":{"path":format!("{k}/{name}"),"size":size,"sha1":sha1}}),
        )
    }
    best
}
pub fn search(v: &Value) -> Result<Vec<Value>> {
    let y = num(&v["year"]);
    if y <= 0 || !matches!(s(&v["kind"]), "movie" | "series") {
        return Ok(vec![]);
    }
    let names = ["title", "originalTitle", "_english"]
        .iter()
        .map(|k| s(&v[*k]))
        .filter(|x| !x.is_empty() && !x.contains(['"', '\\']))
        .map(|x| format!("title:\"{x}\""))
        .collect::<Vec<_>>()
        .join(" OR ");
    if names.is_empty() {
        return Ok(vec![]);
    }
    let q = format!("mediatype:movies AND year:{y} AND ({names})");
    let query = || {
        read(
            client()
                .get("https://archive.org/advancedsearch.php")
                .query(&[
                    ("q", q.as_str()),
                    ("output", "json"),
                    ("rows", "20"),
                    ("fl[]", "identifier,title,year,licenseurl"),
                ]),
        )
    };
    // Retry only the read-only lookup, never a submission or a rate limit.
    let data = match query() {
        Err("来源暂时不可用") => query().map_err(|reason| match reason {
            "来源暂时不可用" => "Internet Archive 检索连接失败，已重试一次",
            other => other,
        })?,
        result => result?,
    };
    let mut out = vec![];
    for doc in rows(&data["response"]["docs"])
        .iter()
        .filter(|d| episode(v, s(&d["title"])).is_some() || disc_title(v, s(&d["title"])))
        .take(4)
    {
        if let Ok(record) = metadata(s(&doc["identifier"]))
            && let Some(row) = item(v, doc, &record)
        {
            out.push(row)
        }
    }
    Ok(out)
}
pub fn space(j: &Value) -> Result<()> {
    let size = j["_file"]["size"]
        .as_u64()
        .filter(|n| (1..=9 << 30).contains(n))
        .ok_or(INVALID)?;
    let reserved = var("MIN_GIB")
        .parse::<u64>()
        .unwrap_or(5)
        .saturating_mul(1 << 30);
    for (kind, factor) in [("stage", 3), ("series", 1)] {
        if available(&delivery::root(kind)?)? < reserved.saturating_add(size * factor) {
            return Err("光盘提取空间不足");
        }
    }
    Ok(())
}
fn available(root: &Path) -> Result<u64> {
    let d = statvfs(root).map_err(|_| INVALID)?;
    Ok(d.f_bavail.saturating_mul(d.f_frsize))
}
pub fn torrent(j: &Value) -> Result<Vec<u8>> {
    let k = root(j)?;
    let data = metadata(k)?;
    let filename = format!("{k}_archive.torrent");
    let records = rows(&data["files"])
        .iter()
        .filter(|r| r["name"] == filename && r["format"] == "Archive BitTorrent" && public(r))
        .collect::<Vec<_>>();
    let [record] = records.as_slice() else {
        return Err(INVALID);
    };
    let sha1 = downloads::digest(s(&record["sha1"])).ok_or(INVALID)?;
    let path = s(&data["dir"])
        .strip_suffix(k)
        .filter(|p| matches(r"^/[0-9]{1,4}/items/$", p))
        .ok_or(INVALID)?;
    let servers = ["d1", "d2", "server"]
        .iter()
        .map(|x| s(&data[*x]))
        .filter(|h| matches(r"^(?:ia|dn)[0-9]{3,9}\.[a-z]{2}\.archive\.org$", h))
        .map(|host| format!("https://{host}{path}"))
        .collect::<BTreeSet<_>>();
    for server in &servers {
        let Ok(raw) = fetch(&format!("{server}{k}/{filename}")) else {
            continue;
        };
        if raw.len() as i64 != integer(&record["size"])
            || downloads::hex(&Sha1::digest(&raw)) != sha1
        {
            continue;
        }
        let mut buf = b"d4:info".to_vec();
        buf.extend(downloads::info_bytes(&raw).ok_or(INVALID)?);
        buf.extend(b"8:url-listl");
        for seed in &servers {
            buf.extend(format!("{}:{seed}", seed.len()).as_bytes())
        }
        buf.extend(b"ee");
        return Ok(buf);
    }
    Err(INVALID)
}
fn safe(k: &str, path: &str) -> bool {
    path.starts_with(&format!("{k}/"))
        && !path.contains(['\\', ':'])
        && !path.chars().any(char::is_control)
        && path.split('/').all(|x| !matches!(x, "" | "." | ".."))
}
type Files = BTreeMap<u64, (String, u64)>;
fn table(k: &str, rows: &[Value]) -> Result<(Files, BTreeSet<u64>)> {
    let mut files = Files::new();
    let mut names = BTreeSet::new();
    let mut active = BTreeSet::new();
    for r in rows {
        let index = r["index"].as_u64().ok_or(INVALID)?;
        let name = s(&r["name"]);
        let size = r["size"].as_u64().ok_or(INVALID)?;
        let priority = r["priority"].as_u64().ok_or(INVALID)?;
        if !safe(k, name)
            || !names.insert(name.nfc().collect::<String>().to_lowercase())
            || files.insert(index, (name.to_owned(), size)).is_some()
            || !matches!(priority, 0 | 1 | 6 | 7)
            || r["progress"].as_f64() != Some(0.)
        {
            return Err(INVALID);
        }
        if priority != 0 {
            active.insert(index);
        }
    }
    Ok((files, active))
}
pub fn prepare(qb: &Qb, j: &Value, t: &Value) -> Result<bool> {
    let k = root(j)?;
    let f = &j["_file"];
    let hash = s(&t["hash"]);
    let path = s(&f["path"]);
    if !safe(k, path)
        || !(delivery::video(Path::new(path)) || disc_path(j, Path::new(path)))
        || downloads::digest(s(&f["sha1"])).is_none()
        || num(&f["size"]) < 1
    {
        return Err(INVALID);
    }
    let mut before = None;
    for _ in 0..3 {
        let tasks = qb.tasks()?;
        let task = downloads::task(&tasks, j)?.ok_or(INVALID)?;
        if !matches!(s(&task["state"]), "stoppedDL" | "pausedDL")
            || task["progress"].as_f64() != Some(0.)
            || ["completed", "downloaded", "downloaded_session", "dlspeed"]
                .iter()
                .any(|key| task.get(*key).is_some_and(|x| x.as_u64() != Some(0)))
        {
            return Err(INVALID);
        }
        let list = read(qb.get("torrents/files").query(&[("hash", hash)]))?;
        let (files, mut active) = table(k, list.as_array().ok_or(INVALID)?)?;
        if files.is_empty() {
            return Ok(false);
        }
        if before.as_ref().is_some_and(|old| old != &files) {
            return Err(INVALID);
        }
        let index = files
            .iter()
            .find(|(_, (p, n))| p == path && f["size"] == *n)
            .map(|(i, _)| *i)
            .ok_or(INVALID)?;
        before = Some(files);
        let (ids, priority) = if !active.remove(&index) {
            (index.to_string(), "1")
        } else if active.is_empty() {
            return Ok(true);
        } else {
            (
                active
                    .iter()
                    .map(u64::to_string)
                    .collect::<Vec<_>>()
                    .join("|"),
                "0",
            )
        };
        bytes(qb.post("torrents/filePrio").form(&[
            ("hash", hash),
            ("id", &ids),
            ("priority", priority),
        ]))?;
    }
    Ok(false)
}
pub fn verify(show: &Value, j: &Value, path: &Path, base: &Path) -> Result<()> {
    let k = root(j)?;
    let f = &j["_file"];
    if !safe(k, s(&f["path"]))
        || base.join(s(&f["path"])) != path
        || !(disc_path(j, path) && disc_title(show, &format!("{} DVD", delivery::stem(path)))
            || delivery::video(path) && episode(show, &delivery::stem(path)) == Some(num(&j["n"])))
    {
        return Err(INVALID);
    }
    let before = delivery::identity(path)?;
    if before[2] != f["size"] {
        return Err(INVALID);
    }
    verify_contents(path, f, &before)
}

fn verify_contents(path: &Path, f: &Value, before: &Value) -> Result<()> {
    let mut file = File::open(path).map_err(|_| INVALID)?;
    let mut hash = Sha1::new();
    let mut buf = vec![0_u8; 131072];
    loop {
        let n = file.read(&mut buf).map_err(|_| INVALID)?;
        if n == 0 {
            break;
        }
        hash.update(&buf[..n]);
    }
    if f["sha1"] != downloads::hex(&hash.finalize()) || *before != delivery::identity(path)? {
        return Err(INVALID);
    }
    Ok(())
}
