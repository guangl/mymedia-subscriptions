//! Evaluate delivery evidence without access to library storage or files.
use serde::Deserialize;
use serde_json::{Value, json};
use std::collections::{BTreeMap, HashMap};

pub const BATCH: usize = 256;
pub struct Delivery {
    pub tag: String,
    pub prefix: String,
    pub kind: String,
    pub episode: Option<(u64, u64)>,
}

pub fn delivery(state: &Value, tag: &str, receipt: &Value) -> Option<Delivery> {
    let job = &state["jobs"][tag];
    if job["state"] != "完成" || job["tag"] != tag {
        return None;
    }
    let show = &state["shows"][job["key"].as_str()?];
    let kind = show["kind"].as_str()?;
    if job.get("kind").is_some_and(|value| value != kind) {
        return None;
    }
    let episode = match kind {
        "movie" | "av" => None,
        "series" | "anime" => {
            let season = show["season"].as_u64()?;
            let number = job["n"].as_u64()?;
            let special = kind == "anime"
                && season == 0
                && show["total"] == 1
                && show["start"] == number
                && show["end"] == number
                && number <= 5000
                && show["bgm"].as_u64()? > 0;
            if number == 0 || !special && !(1..=999).contains(&season) {
                return None;
            }
            Some((season, number))
        }
        _ => return None,
    };
    let [device, inode, size, modified] = receipt.as_array()?.as_slice() else {
        return None;
    };
    let (device, inode, size, ns) = (
        device.as_u64()?,
        inode.as_u64()?,
        size.as_u64()?,
        modified.as_i64()?,
    );
    if inode == 0 || size == 0 {
        return None;
    }
    // Match the media::version stamp through mtime. Rename and linking can
    // change ctime without changing the file delivered by the downloader.
    let seconds = ns.div_euclid(1_000_000_000);
    let nanos = ns.rem_euclid(1_000_000_000);
    Some(Delivery {
        tag: tag.to_owned(),
        prefix: format!("{device}:{inode}:{size}:{seconds}:{nanos}:"),
        kind: if kind == "anime" { "series" } else { kind }.to_owned(),
        episode,
    })
}

pub fn latest(state: &Value, receipts: &Value) -> Vec<Delivery> {
    let mut jobs: Vec<_> = receipts
        .as_object()
        .into_iter()
        .flatten()
        .filter_map(|(tag, proof)| delivery(state, tag, proof))
        .collect();
    if jobs.len() > BATCH {
        // History can be much longer than the recent transfers visible in the
        // dashboard. Never choose the batch by random downloader tag order.
        let at = |job: &Delivery| state["jobs"][&job.tag]["at"].as_f64().unwrap_or_default();
        jobs.select_nth_unstable_by(BATCH, |a, b| at(b).total_cmp(&at(a)));
        jobs.truncate(BATCH);
    }
    jobs
}

// The query returns only readiness evidence. Keep all reasons on an allowlist:
// catalogue notes, worker failures, paths and subtitle contents are private.
#[derive(Deserialize)]
pub struct Evidence {
    pub index: usize,
    item_id: Option<String>,
    poster: Option<String>,
    pub path: String,
    pub fingerprint: String,
    kind: String,
    season: String,
    episode: String,
    available: bool,
    organizing: bool,
    video: bool,
    audio: bool,
    scrape: String,
    pub language: String,
    #[serde(skip)]
    language_known: bool,
    labels: BTreeMap<String, String>,
    target: bool,
    subtitles: Option<String>,
    translating: bool,
}

pub fn pending(stage: &'static str, reason: &'static str) -> Value {
    json!({"ready":false,"stage":stage,"reason":reason})
}

impl Evidence {
    pub fn movie_id(&self, job: &Delivery) -> Option<&str> {
        self.item_id.as_deref().filter(|_| {
            self.available
                && !self.organizing
                && self.kind == job.kind
                && matches!(self.kind.as_str(), "movie" | "av" | "series")
        })
    }

    pub fn movie_poster(&self, job: &Delivery) -> Option<&str> {
        if self.available && self.kind == job.kind && matches!(self.kind.as_str(), "movie" | "av") {
            return self.poster.as_deref();
        }
        None
    }

    pub fn needs_file_check(&self) -> bool {
        self.available && !self.organizing && self.scrape == "done" && self.target
    }
    pub fn unavailable(&mut self) {
        self.available = false;
    }
    pub fn assess_text(&mut self, locale: &str, localized: fn(&str, &str, &str) -> bool) {
        self.language_known = !locale.is_empty();
        if self.scrape == "done"
            && self.language_known
            && self.labels.iter().any(|(k, t)| !localized(locale, k, t))
        {
            self.scrape = "translation".into();
        }
        self.labels.clear();
    }
    pub fn check(&self, job: &Delivery) -> Value {
        if self.kind != job.kind {
            return pending("awaiting_catalog", "媒体库类型与订阅不符，需核对");
        }
        if self.organizing {
            return pending("organizing", "等待完成入库整理或复核文件操作");
        }
        if !self.available {
            return pending("media", "文件或媒体库当前不可播放");
        }
        if !self.video {
            return pending("media", "尚未确认有效视频和时长");
        }
        if !self.audio {
            return pending("media", "尚未确认有效音轨");
        }
        if let Some((season, number)) = job.episode
            && (self.season.parse::<u64>() != Ok(season)
                || self.episode.parse::<u64>() != Ok(number))
        {
            return pending("metadata", "媒体库季集编号与订阅不符，需核对");
        }
        match self.scrape.as_str() {
            "done" => {}
            "paused" => return pending("metadata", "资料采集已暂停"),
            "cancelled" => return pending("metadata", "资料采集已取消"),
            "failed" => return pending("metadata", "资料采集失败，等待复查"),
            "running" => return pending("metadata", "正在采集作品资料"),
            "missing" => return pending("metadata", "标题或简介待补全"),
            "episode" => return pending("metadata", "分集资料待补全或复查"),
            "translation" => return pending("translation", "资料待翻译为媒体库语言"),
            "unconfirmed" => return pending("metadata", "作品匹配尚未确认"),
            _ => return pending("metadata", "等待采集作品资料"),
        }
        if !self.language_known {
            return pending("subtitles", "媒体库字幕语言尚未确认");
        }
        match self.subtitles.as_deref() {
            Some("failed") if self.translating => {
                pending("translation", "字幕翻译或校对失败，等待复查")
            }
            Some("queued" | "retrying") if self.translating => {
                pending("translation", "等待字幕翻译重试")
            }
            Some("retrying") => pending("subtitles", "字幕尚未通过验收，等待自动重试"),
            Some("failed") => pending("subtitles", "字幕处理失败，等待复查"),
            Some("paused") => pending("subtitles", "字幕处理已暂停"),
            Some("cancelled") => pending("subtitles", "字幕处理已取消"),
            Some("running") if self.translating => pending("translation", "正在翻译或校对字幕"),
            Some("running") => pending("subtitles", "正在核对或补齐字幕"),
            Some("done") | None if self.target => {
                json!({"ready":true,"stage":"ready","reason":"媒体库已就绪"})
            }
            Some("done") | None => pending("subtitles", "尚未确认媒体库语言字幕"),
            _ => pending("subtitles", "等待字幕处理"),
        }
    }
}
pub fn apply(
    state: &mut Value,
    jobs: &[Delivery],
    matches: Option<&[Vec<Evidence>]>,
    valid_poster: fn(&str) -> bool,
) {
    let mut posters = HashMap::new();
    for (index, job) in jobs.iter().enumerate() {
        let result = match matches.map(|all| all[index].as_slice()) {
            None => pending("unavailable", "暂时无法核对媒体库"),
            Some([]) => pending("awaiting_catalog", "已交付，等待媒体库扫描确认"),
            Some([item]) => {
                if let Some(poster) = item.movie_poster(job).filter(|url| valid_poster(url))
                    && let Some(key) = state["jobs"][&job.tag]["key"].as_str()
                {
                    posters.insert(key.to_owned(), poster);
                }
                if let Some(id) = item.movie_id(job) {
                    state["jobs"][&job.tag]["movieId"] = Value::String(id.to_owned());
                }
                item.check(job)
            }
            Some(_) => pending("awaiting_catalog", "匹配到多个媒体条目，需核对"),
        };
        state["jobs"][&job.tag]["readiness"] = result;
    }
    if let Some(items) = state.get_mut("items").and_then(Value::as_array_mut) {
        for item in items {
            if let Some(poster) = item["id"].as_str().and_then(|key| posters.get(key)) {
                item["image"] = Value::String((*poster).to_owned());
            }
        }
    }
}

pub fn prepare(v: &mut Value) {
    let available = v["retired"] == false
        && v["held"] == false
        && v["problem"] == ""
        && v["present"] == true
        && v["mounted"] == true
        && v["linked"] == true
        && matches!(v["kind"].as_str(), Some("movie" | "series"));
    let organizing = v["note"] == "等待入库整理"
        || v["attempt"]
            .as_str()
            .map_or(v["incoming"] == true, |s| s != "已完成");
    v["available"] = json!(available);
    v["organizing"] = json!(organizing);
    if v["provider"] == "av" || v["library_provider"] == "av" {
        v["kind"] = json!("av");
    }
    v["video"] = json!(
        v["codec"].as_str().is_some_and(|s| !s.trim().is_empty())
            && ["width", "height", "duration"]
                .iter()
                .all(|&key| v[key].as_f64().is_some_and(|n| n > 0.))
    );
    v["audio"] = json!(v["audio"].as_array().is_some_and(|tracks| {
        tracks
            .iter()
            .any(|t| t.as_str().is_some_and(|s| !s.is_empty()))
    }));
}
