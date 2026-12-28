use reqwest::Url;
use sha1::{Digest, Sha1};
pub fn digest(value: &str) -> Option<String> {
    (value.len() == 40
        && value.bytes().all(|c| c.is_ascii_hexdigit())
        && value.bytes().any(|c| c != b'0'))
    .then(|| value.to_lowercase())
}
pub fn magnet(url: &str) -> Option<String> {
    if !url.starts_with("magnet:?") || url.len() > 8192 {
        return None;
    }
    let link = Url::parse(url).ok()?;
    let mut ids = link
        .query_pairs()
        .filter(|(k, _)| k == "xt")
        .filter_map(|(_, x)| {
            x.to_ascii_lowercase()
                .strip_prefix("urn:btih:")
                .map(str::to_owned)
        });
    let hash = ids.next()?;
    if ids.next().is_some() {
        return None;
    }
    if hash.len() == 32 {
        let mut acc = 0u32;
        let mut bits = 0;
        let mut hex = String::new();
        for c in hash.bytes() {
            let n = b"abcdefghijklmnopqrstuvwxyz234567"
                .iter()
                .position(|x| *x == c)?;
            acc = (acc << 5) | n as u32;
            bits += 5;
            while bits >= 4 {
                bits -= 4;
                hex.push(char::from_digit((acc >> bits) & 15, 16)?)
            }
        }
        return digest(&hex);
    }
    digest(&hash)
}
// Preserve original bencoded bytes. Re-encoding the dictionary changes the ID.
pub fn skip(data: &[u8], mut pos: usize, depth: u8) -> Option<usize> {
    if depth > 48 {
        return None;
    }
    let token = *data.get(pos)?;
    pos += 1;
    match token {
        b'0'..=b'9' => {
            let start = pos - 1;
            let mut size = usize::from(token - b'0');
            while data.get(pos)?.is_ascii_digit() && pos - start < 10 {
                size = size
                    .checked_mul(10)?
                    .checked_add(usize::from(data[pos] - b'0'))?;
                pos += 1
            }
            if data.get(pos) != Some(&b':') {
                return None;
            }
            pos.checked_add(1)?
                .checked_add(size)
                .filter(|end| *end <= data.len())
        }
        b'i' => {
            let end = data[pos..].iter().take(24).position(|x| *x == b'e')? + pos;
            std::str::from_utf8(&data[pos..end])
                .ok()?
                .parse::<i64>()
                .ok()?;
            Some(end + 1)
        }
        b'd' | b'l' => {
            while *data.get(pos)? != b'e' {
                if token == b'd' {
                    if !data.get(pos)?.is_ascii_digit() {
                        return None;
                    }
                    pos = skip(data, pos, depth + 1)?
                }
                pos = skip(data, pos, depth + 1)?;
            }
            Some(pos + 1)
        }
        _ => None,
    }
}
pub fn hex(bytes: &[u8]) -> String {
    bytes.iter().map(|b| format!("{b:02x}")).collect()
}
pub fn torrent_hash(data: &[u8]) -> Option<String> {
    Some(hex(&Sha1::digest(info_bytes(data)?)))
}
pub fn info_bytes(data: &[u8]) -> Option<&[u8]> {
    if !data.starts_with(b"d") || !data.ends_with(b"e") {
        return None;
    }
    let mut pos = 1;
    let mut hash = None;
    while pos < data.len() - 1 {
        if !data[pos].is_ascii_digit() {
            return None;
        }
        let start = skip(data, pos, 1)?;
        let end = skip(data, start, 1)?;
        if &data[pos..start] == b"4:info" {
            if hash.is_some() || data[start] != b'd' {
                return None;
            }
            hash = Some(&data[start..end]);
        }
        pos = end;
    }
    if pos == data.len() - 1 { hash } else { None }
}
