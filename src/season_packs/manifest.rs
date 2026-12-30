//! Accept only flat season directories with a unique main video per episode.
use crate::{
    num, releases,
    torrent::{skip, torrent_hash},
};
use regex::Regex;
use serde_json::{Value, json};
use std::collections::{BTreeMap, BTreeSet};
use std::path::Path;

#[cfg(any(test, feature = "fixtures"))]
#[path = "../../tests/unit/season_packs/manifest/tests.rs"]
pub mod tests;

pub const INVALID: &str = "整季种子或分集清单不匹配";

pub fn string(raw: &[u8]) -> Option<&str> {
    if !raw.first()?.is_ascii_digit() {
        return None;
    }
    std::str::from_utf8(&raw[raw.iter().position(|&x| x == b':')? + 1..]).ok()
}
pub fn integer(raw: &[u8]) -> Option<u64> {
    std::str::from_utf8(raw.strip_prefix(b"i")?.strip_suffix(b"e")?)
        .ok()?
        .parse()
        .ok()
}
pub fn items(raw: &[u8], kind: u8) -> Option<Vec<&[u8]>> {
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
pub fn dict(raw: &[u8]) -> Option<BTreeMap<&str, &[u8]>> {
    let fields = items(raw, b'd')?;
    let mut out = BTreeMap::new();
    for pair in fields.as_chunks::<2>().0 {
        if out.insert(string(pair[0])?, pair[1]).is_some() {
            return None;
        }
    }
    (out.len() * 2 == fields.len()).then_some(out)
}
pub fn safe(name: &str) -> bool {
    !name.is_empty()
        && name.len() <= 240
        && !name.starts_with('.')
        && !name.contains(['/', '\\', ':'])
        && !name.chars().any(char::is_control)
}

struct FlatPack<'a> {
    root: &'a str,
    sizes: BTreeMap<&'a str, u64>,
    videos: Vec<&'a str>,
}

fn flat(data: &[u8], count: i64) -> Option<FlatPack<'_>> {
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
    Some(FlatPack {
        root,
        sizes,
        videos,
    })
}

// Verify all episode numbers, never divide the total byte size by an
// advertised count. Generic packs need an explicit season on every video.
pub(crate) fn complete_episode(data: &[u8], season: i64, target: i64) -> Option<Value> {
    let info = dict(dict(data)?.get("info")?)?;
    let mut videos = 0;
    for raw in items(info.get("files")?, b'l')? {
        let file = dict(raw)?;
        let parts = items(file.get("path")?, b'l')?;
        let name = string(parts.first()?)?;
        if crate::file_names::video(Path::new(name)) {
            videos += 1;
            if !releases::episode(name).is_some_and(|(s, _)| s == season) {
                return None;
            }
        }
    }
    anime_episode(data, season, 1, videos, target)
}

// A range in the feed is advertised at the size of the entire torrent.
// Accept bare episode numbers only in a consistent first-season sequence.
pub(crate) fn anime_episode(
    data: &[u8],
    season: i64,
    first: i64,
    last: i64,
    target: i64,
) -> Option<Value> {
    if first < 1 || !(first..=last).contains(&target) || last > 9999 {
        return None;
    }
    let pack = flat(data, last - first + 1)?;
    let marker =
        Regex::new(r"(?i)(?: - |(?:^|[ ._-])S([0-9]{1,3})E|\[)([0-9]{1,4})(?:v[0-9]+)?\b").unwrap();
    let other_season =
        Regex::new(r"(?i)(?:^|[^a-z0-9])(?:s(?:eason)?[ ._-]*[0-9]+|第[0-9]+季)(?:$|[^a-z0-9])")
            .unwrap();
    let sample = Regex::new(r"(?i)(?:^|[^a-z0-9])(?:sample|trailer|preview|ncop|nced|ova|sp|pv|样片|特典)(?:$|[^a-z0-9])").unwrap();
    let mut prefix = None;
    let mut numbers = BTreeSet::new();
    let mut selected = None;
    for (&name, &size) in &pack.sizes {
        let path = Path::new(name);
        if !crate::file_names::video(path) {
            continue;
        }
        let stem = path.file_stem()?.to_str()?;
        let mut matches = marker
            .captures_iter(stem)
            .filter(|c| !matches!(&c[2], "1080" | "2160" | "720" | "480"));
        let captures = matches.next()?;
        let number = captures[2].parse::<i64>().ok()?;
        let series = &stem[..captures.get(2)?.start()];
        let suffix = &stem[captures.get(0)?.end()..];
        let suffix = if captures[0].starts_with('[') {
            suffix.strip_prefix(']')?
        } else {
            suffix
        };
        if matches.next().is_some()
            || sample.is_match(stem)
            || other_season.is_match(stem)
            || (captures.get(1).is_none() && !suffix.is_empty() && !suffix.starts_with(" ["))
            || prefix.replace(series).is_some_and(|old| old != series)
            || captures.get(1).map_or("1", |m| m.as_str()).parse::<i64>() != Ok(season)
            || releases::episode(stem).is_some_and(|id| id != (season, number))
            || !numbers.insert(number)
        {
            return None;
        }
        if number == target {
            selected = Some(json!({
                "path":format!("{}/{name}",pack.root), "size":size,
                "digest":torrent_hash(data)?, "fileCount":pack.sizes.len(),
                "season":season, "episode":target
            }));
        }
    }
    if !numbers.into_iter().eq(first..=last) {
        return None;
    }
    selected
}

pub fn parse(data: &[u8], hash: &str, show: &Value, names: &[String]) -> Option<Value> {
    if torrent_hash(data)? != hash {
        return None;
    }
    let count = num(&show["total"]);
    let FlatPack {
        root,
        sizes,
        videos,
    } = flat(data, count)?;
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
