//! Accept only flat season directories with a unique main video per episode.
use crate::{
    Result,
    downloads::{skip, torrent_hash},
    num, releases, s,
};
use serde_json::{Value, json};
use std::collections::{BTreeMap, BTreeSet};
use std::path::Path;

#[cfg(test)]
#[path = "../../tests/unit/season_packs/manifest/tests.rs"]
mod tests;

pub(super) const INVALID: &str = "整季种子或分集清单不匹配";

fn string(raw: &[u8]) -> Option<&str> {
    if !raw.first()?.is_ascii_digit() {
        return None;
    }
    std::str::from_utf8(&raw[raw.iter().position(|&x| x == b':')? + 1..]).ok()
}
fn integer(raw: &[u8]) -> Option<u64> {
    std::str::from_utf8(raw.strip_prefix(b"i")?.strip_suffix(b"e")?)
        .ok()?
        .parse()
        .ok()
}
fn items(raw: &[u8], kind: u8) -> Option<Vec<&[u8]>> {
    let data = raw.strip_prefix(&[kind])?.strip_suffix(b"e")?;
    let mut result = Vec::new();
    let mut pos = 0;
    while pos < data.len() {
        if result.len() >= 2048 {
            return None;
        }
        let end = skip(data, pos, 0)?;
        result.push(&data[pos..end]);
        pos = end;
    }
    Some(result)
}
fn dict(raw: &[u8]) -> Option<BTreeMap<&str, &[u8]>> {
    let fields = items(raw, b'd')?;
    let mut out = BTreeMap::new();
    for pair in fields.as_chunks::<2>().0 {
        if out.insert(string(pair[0])?, pair[1]).is_some() {
            return None;
        }
    }
    (out.len() * 2 == fields.len()).then_some(out)
}
pub(super) fn safe(name: &str) -> bool {
    !name.is_empty()
        && name.len() <= 240
        && !name.starts_with('.')
        && !name.contains(['/', '\\', ':'])
        && !name.chars().any(char::is_control)
}

pub(super) fn parse(data: &[u8], hash: &str, show: &Value, names: &[String]) -> Option<Value> {
    if torrent_hash(data)? != hash {
        return None;
    }
    let mut info = dict(dict(data)?.get("info")?)?;
    if let Some(private) = info.remove("private")
        && integer(private)? != 0
    {
        return None;
    }
    let root = string(info.get("name")?)?;
    if !safe(root) || info.len() != 4 {
        return None;
    }
    let piece = integer(info.get("piece length")?)?;
    if !piece.is_power_of_two() || !(16384..=64 * 1024 * 1024).contains(&piece) {
        return None;
    }
    let mut sizes = BTreeMap::new();
    let mut videos = vec![];
    let mut subs = vec![];
    for file in items(info.get("files")?, b'l')? {
        let file = dict(file)?;
        let paths = items(file.get("path")?, b'l')?;
        if paths.len() != 1 || file.len() != 2 {
            return None;
        }
        let path = string(paths[0])?;
        let size = integer(file.get("length")?)?;
        if !safe(path) || size == 0 || size > 64 << 30 || sizes.insert(path, size).is_some() {
            return None;
        }
        let file = Path::new(path);
        match file.extension()?.to_str()?.to_ascii_lowercase().as_str() {
            "mkv" | "mp4" if size >= 1 << 20 => videos.push(file.file_stem()?.to_str()?),
            "srt" | "ass" | "ssa" | "vtt" if size < 16 << 20 => subs.push(path),
            _ => return None,
        }
    }
    let count = num(&show["total"]);
    let pieces = info.get("pieces")?;
    let bytes = sizes.values().sum::<u64>().div_ceil(piece) * 20;
    if !pieces.starts_with(format!("{bytes}:").as_bytes())
        || videos.len() as i64 != count
        || !(2..=100).contains(&count)
        || subs.iter().any(|sub| {
            videos
                .iter()
                .filter(|&&stem| sub.strip_prefix(stem).is_some_and(|x| x.starts_with('.')))
                .count()
                != 1
        })
    {
        return None;
    }
    for alias in names {
        let mut v = show.clone();
        v["title"] = json!(alias);
        v["originalTitle"] = Value::Null;
        let numbers: BTreeSet<_> = videos
            .iter()
            .filter_map(|stem| releases::number(&v, stem))
            .collect();
        if numbers.iter().copied().eq(1..=count) {
            return Some(
                json!({"root":root,"sizes":sizes,"alias":alias,"ref":show["ref"],"season":show["season"],"digest":hash}),
            );
        }
    }
    None
}

pub(super) fn verify(show: &Value, job: &Value) -> Result<()> {
    let pack = &job["_pack"];
    let episodes = crate::rows(&job["_episodes"]);
    let all = 1..=num(&show["total"]);
    let subset = job["_wanted"].is_array()
        && job["_xl"].is_null()
        && !episodes.is_empty()
        && episodes.iter().all(|n| all.contains(&num(n)))
        && episodes
            .windows(2)
            .all(|pair| num(&pair[0]) < num(&pair[1]))
        && episodes.contains(&job["n"]);
    if show["kind"] != "series"
        || show["ref"] != pack["ref"]
        || show["season"] != pack["season"]
        || s(&job["hash"]).to_ascii_lowercase() != s(&pack["digest"])
        || !safe(s(&pack["root"]))
        || !(2..=100).contains(&num(&show["total"]))
        || !subset && !episodes.iter().map(num).eq(all)
    {
        return Err(INVALID);
    }
    Ok(())
}
