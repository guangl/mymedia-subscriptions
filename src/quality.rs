//! Catalogue-bound quality checks and recoverable replacements.
use crate::{
    Result, Service,
    delivery::{self, identity, probe},
    downloads::{self, Qb},
    entries, feeds, id, merge, model, now, num, project, releases, remove, rows, s,
};
use regex::Regex;
#[cfg(not(test))]
use rustix::fs::statvfs;
use serde_json::{Value, json};
use std::path::{Component, Path, PathBuf};
#[cfg(test)]
use tests::statvfs;

pub fn public(job: &Value) -> Value {
    let mut v = project(
        job,
        &[
            "tag", "movieId", "at", "title", "state", "progress", "speed", "version",
        ],
    );
    if job["phase"].is_string() {
        v["state"] = job["phase"].clone()
    }
    v
}
pub fn snapshot(st: &Value, out: &mut Value) {
    let jobs = &st["_upgrades"];
    let queue = &st["_quality"];
    let mut upgrades: Vec<_> = entries(jobs).map(|(_, j)| public(j)).collect();
    for (k, title) in entries(&queue["manual"]).filter(|(k, _)| jobs[*k].is_null()) {
        upgrades.push(json!({"movieId":k,"title":title,"at":0,"tag":format!("queued-{k}"),"state":"排队检查","progress":0,"speed":0,"version":{"title":""}}))
    }
    upgrades.extend(
        rows(&queue["recent"])
            .iter()
            .filter(|x| {
                jobs[s(&x["movieId"])].is_null() && queue["manual"][s(&x["movieId"])].is_null()
            })
            .cloned(),
    );
    if !upgrades.is_empty() {
        out["upgrades"] = json!(upgrades)
    }
    if queue["month"].is_string() {
        let remaining = rows(&queue["remaining"]);
        let pending = remaining
            .iter()
            .filter(|k| !jobs[s(k)].is_null() || !queue["later"][s(k)].is_null())
            .count() as i64;
        out["qualityScan"] = json!({"month":queue["month"],"total":num(&queue["checked"])+remaining.len()as i64,"checked":num(&queue["checked"])+pending,"pending":pending,"upgraded":num(&queue["upgraded"]),"failed":num(&queue["failed"])})
    }
}
pub fn update(j: &mut Value, tasks: &[Value]) -> Result<Option<Value>> {
    let t = downloads::task(tasks, j)?.cloned();
    if let Some(t) = &t {
        let (status, speed) = if downloads::completed(t) {
            ("待核验", 0)
        } else if matches!(s(&t["state"]), "error" | "missingFiles") {
            ("异常", num(&t["dlspeed"]))
        } else {
            ("下载中", num(&t["dlspeed"]))
        };
        merge(
            j,
            json!({"state":status,"speed":speed,"progress":t["progress"]}),
        )
    } else {
        merge(j, json!({"state":"等待下载器确认","speed":0}))
    }
    Ok(t)
}
fn plan(st: &mut Value, b: &Value) -> Result<Value> {
    if st["live"] != true {
        return Ok(json!({}));
    }
    let jobs = st["_upgrades"].clone();
    let q = &mut st["_quality"];
    if !s(&b["month"]).is_empty() && b["month"] != q["month"] {
        if b.get("ids").is_none() {
            return Ok(json!({"due":true}));
        }
        let mut ids = vec![];
        for item in b["ids"].as_array().ok_or("无效队列")? {
            if item.is_string() && !ids.contains(item) {
                ids.push(item.clone())
            }
        }
        merge(
            q,
            json!({"month":b["month"],"remaining":ids,"checked":0,"upgraded":0,"failed":0,"later":{}}),
        )
    }
    for (k, _) in entries(&jobs) {
        if num(&q["retry"][k]) <= now() {
            return Ok(json!({"itemId":k}));
        }
    }
    for k in entries(&q["manual"])
        .chain(entries(&q["later"]))
        .map(|(k, _)| k.as_str())
        .chain(rows(&q["remaining"]).iter().map(s))
    {
        if jobs[k].is_null()
            && (entries(&jobs).next().is_none() || q["later"][k].is_null())
            && num(&q["retry"][k]) <= now()
        {
            return Ok(json!({"itemId":k}));
        }
    }
    Ok(json!({}))
}
fn finish(st: &mut Value, k: &str, reason: &str, changed: bool) -> Value {
    let job = st["_upgrades"][k].clone();
    remove(&mut st["_upgrades"], k);
    let q = &mut st["_quality"];
    let title = crate::catalog::first(&[&q["manual"][k], &job["title"], &q["active"]]).to_string();
    if q["manual"][k].is_string() || job.is_object() || changed {
        let mut recent = rows(&q["recent"]).to_vec();
        recent.retain(|x| x["movieId"] != k);
        recent.insert(0,json!({"movieId":k,"title":title,"tag":format!("result-{k}"),"at":now(),"state":reason,"progress":i64::from(changed),"speed":0,"version":{"title":if q["owner"]==k{s(&q["release"])}else{""}}}));
        recent.truncate(50);
        q["recent"] = json!(recent)
    }
    for field in ["later", "manual", "retry"] {
        if q[field].is_object() {
            remove(&mut q[field], k)
        }
    }
    if rows(&q["remaining"]).contains(&json!(k)) {
        q["remaining"].as_array_mut().unwrap().retain(|x| x != k);
        q["checked"] = json!(num(&q["checked"]) + 1);
        if changed {
            q["upgraded"] = json!(num(&q["upgraded"]) + 1)
        } else if reason != "未找到更优版本" {
            q["failed"] = json!(num(&q["failed"]) + 1)
        }
    }
    if q["owner"] == k {
        for field in ["owner", "active", "release"] {
            remove(q, field)
        }
    }
    json!({"changed":changed,"reason":reason})
}
fn target(item: &Value) -> Result<(PathBuf, Value, Value)> {
    let err = "电影文件已变动或挂载不一致，请刷新媒体库";
    let relative = Path::new(s(&item["relative"]));
    if !delivery::video(relative)
        || !relative
            .components()
            .all(|x| matches!(x, Component::Normal(_)))
    {
        return Err("电影路径无效");
    }
    let kind = match s(&item["kind"]) {
        "anime" => "anime",
        "av" => "av",
        _ if !s(&item["episode"]).is_empty() => "series",
        _ => "movie",
    };
    let p = delivery::root(kind)?.join(relative);
    let fp = s(&item["fingerprint"])
        .split(':')
        .take(5)
        .map(str::parse::<u64>)
        .collect::<std::result::Result<Vec<_>, _>>()
        .map_err(|_| err)?;
    let fingerprint = identity(&p)?;
    if fp.len() != 5
        || fingerprint
            != json!([
                fp[0],
                fp[1],
                fp[2],
                fp[3].saturating_mul(1_000_000_000).saturating_add(fp[4])
            ])
    {
        return Err(err);
    }
    let mut row = project(item, &["title", "originalTitle", "ref"]);
    row["kind"] = json!(kind);
    row["year"] = json!(
        s(&item["year"])
            .parse::<i64>()
            .unwrap_or(num(&item["year"]))
    );
    row["season"] = json!(s(&item["season"]).parse::<i64>().unwrap_or(1));
    let mut show = if kind == "anime" {
        row["bgm"] = json!(
            s(&item["ref"])
                .strip_prefix("bangumi:")
                .and_then(|n| n.parse::<i64>().ok())
                .ok_or("缺少作品编号")?
        );
        model::build(&row, false, false)?
    } else {
        model::build(&row, false, true)?
    };
    show["season"] = row["season"].clone();
    Ok((p, fingerprint, show))
}
fn describe(r: &Value, current: &Value, source: &str) -> Value {
    let title = s(&r["title"]);
    let pick = |options: &[(&'static str, &str)]| {
        options
            .iter()
            .find(|(_, pattern)| model::matches(pattern, title))
            .map_or("", |x| x.0)
    };
    let words = |pattern: &str| {
        Regex::new(pattern)
            .unwrap()
            .find_iter(title)
            .map(|x| x.as_str().to_uppercase())
            .collect::<Vec<_>>()
            .join(" / ")
    };
    let size = num(&r["size"]);
    json!({"title":title,"source":source,"size":size,"seeders":r["seeders"],"height":releases::height(title),"bitrate":(size as f64*8./current["duration"].as_f64().unwrap_or(1.)).round()as i64,
        "medium":pick(&[("BDRemux","(?i)remux"),("蓝光","(?i)blu.?ray|bdrip|蓝光"),("WEB-DL","(?i)web.?dl"),("WEBRip","(?i)webrip")]),
        "codec":pick(&[("HEVC","(?i)hevc|[hx].?265"),("AVC","(?i)avc|[hx].?264"),("AV1","(?i)av1")]),
        "color":pick(&[("杜比视界","(?i)dolby.?vision|DV"),("HDR","(?i)HDR|HLG"),("SDR","(?i)SDR")]),
        "depth":pick(&[("10 bit","(?i)10.?bit|hi10p"),("8 bit","(?i)8.?bit")]),
        "audio":words("(?i)truehd|atmos|flac|e-?ac-?3|ac-?3|aac|opus|dts(?:-hd)?"),"subtitles":words("(?i)简中?|繁中?|簡中?|chs|cht|内封|内嵌|中字")})
}
fn safe(old: &Value, new: &Value, item: &Value, j: &Value, automatic: bool) -> Result<()> {
    let duration = old["duration"].as_f64().unwrap_or_default();
    if (duration - new["duration"].as_f64().unwrap_or_default()).abs() > (duration * 0.01).min(60.0)
        || num(&new["width"]) < num(&old["width"])
        || num(&new["height"]) < num(&old["height"])
    {
        return Err("时长差异过大或分辨率降低，已保留原版");
    }
    if automatic {
        let hdr = |v: &Value| matches!(s(&v["color"]), "HLG" | "HDR PQ");
        if hdr(old) && !hdr(new)
            || num(&new["channels"]) < num(&old["channels"])
            || rows(&old["languages"])
                .iter()
                .any(|x| x != "und" && !rows(&new["languages"]).contains(x))
            || (old["chinese"] == true || item["chinese"] == true) && new["chinese"] != true
        {
            return Err("动态范围、音轨或中文字幕降级，保留原版");
        }
        if new["height"] == old["height"]
            && ((num(&new["bitrate"]) as f64) < num(&old["bitrate"]) as f64 * 1.35
                || new["codec"] != old["codec"] && j["version"]["medium"] != "BDRemux")
        {
            return Err("实测未确认画质提升，保留原版");
        }
    }
    Ok(())
}
fn record(st: &mut Value, k: &str, prior: &Value, new: Value, tag: &str, restore: bool) {
    for (_, episodes) in st["history"].as_object_mut().unwrap() {
        if let Some(map) = episodes.as_object_mut() {
            for r in map.values_mut() {
                if r["device"] == prior[0] && rows(&r["identity"]) == &rows(prior)[1..] {
                    r["device"] = new[0].clone();
                    r["identity"] = json!(&rows(&new)[1..])
                }
            }
        }
    }
    let mut revisions = rows(&st["_revisions"][k]).to_vec();
    if restore {
        revisions.pop();
    } else {
        revisions.push(json!({"original":prior,"current":new,"tag":tag}));
        remove(&mut st["_upgrades"], k)
    }
    st["_revisions"][k] = json!(revisions)
}
fn best_version<'a>(options: &'a [Value], current: &Value) -> Option<&'a Value> {
    let codec = match s(&current["codec"]) {
        "H264" => "AVC",
        other => other,
    };
    options
        .iter()
        .filter(|v| {
            v["seeders"] != 0
                && (num(&v["height"]) > num(&current["height"])
                    || v["height"] == current["height"]
                        && num(&v["size"]) as f64 >= num(&current["size"]) as f64 * 1.35
                        && (matches!(s(&v["medium"]), "BDRemux" | "蓝光")
                            || !codec.is_empty() && v["codec"] == codec))
        })
        .max_by_key(|v| {
            (
                num(&v["height"]),
                v["medium"] == "BDRemux",
                v["medium"] == "蓝光",
                !s(&v["subtitles"]).is_empty(),
                num(&v["bitrate"]),
                num(&v["seeders"]),
            )
        })
}

fn check_space(folder: &Path, size: u64) -> Result<()> {
    let d = statvfs(folder).map_err(|_| "无法读取磁盘信息")?;
    if size == 0
        || d.f_bavail * d.f_frsize
            < size
                .saturating_mul(2)
                .saturating_add((100 << 30).min(d.f_blocks * d.f_frsize / 10))
    {
        return Err("预留空间不足或大小未知");
    }
    Ok(())
}

fn verify_replacement(op: &str, j: &Value, src: &Path, checked: &Value) -> Result<()> {
    let automatic = op == "advance";
    if !automatic && (op != "replace" || j["checked"] != *checked) || identity(src)? != *checked {
        return Err("请先核验新文件并确认替换");
    }
    Ok(())
}

fn cache_choices(service: &Service, records: Vec<(String, Value)>) {
    let mut cache = service.choices.lock().unwrap();
    let map = cache.as_object_mut().unwrap();
    let timestamp = now();
    map.retain(|_, v| num(&v["until"]) > timestamp);
    // Make space for the whole response before inserting its random choice IDs.
    let excess = (map.len() + records.len()).saturating_sub(1000);
    if excess > 0 {
        let mut expiry: Vec<_> = map
            .iter()
            .map(|(key, v)| (num(&v["until"]), key.clone()))
            .collect();
        expiry.sort_unstable();
        for (_, key) in expiry.into_iter().take(excess) {
            map.remove(&key);
        }
    }
    map.extend(records);
}

fn operate(service: &Service, st: &mut Value, b: &Value) -> Result<Value> {
    let item = &b["_movie"];
    let k = s(&item["itemId"]);
    let op = s(&b["op"]);
    let (path, prior, mut show) = target(item)?;
    let current = probe(&path)?;
    let n = s(&item["episode"]).parse::<i64>().unwrap_or(1);
    let revision = rows(&st["_revisions"][k])
        .last()
        .filter(|x| x["current"] == prior)
        .map(|x| x["tag"].clone())
        .unwrap_or_default();
    let mut j = st["_upgrades"][k].clone();
    if op == "status" && j.is_null() {
        return Ok(json!({"current":current,"restore":revision}));
    }
    delivery::guard(s(&show["kind"]))?;
    let automatic = op == "advance";
    if op == "search" || automatic && j.is_null() {
        let anime = show["kind"] == "anime";
        let (list, errors) = if anime {
            feeds::releases(service, &show)
        } else {
            match releases::search(st, &mut show) {
                Ok(rows) => (rows, vec![]),
                Err(e) => (vec![], vec![e.to_owned()]),
            }
        };
        let mut options = vec![];
        let mut records = vec![];
        let until = now() + 900;
        for r in list {
            if (if anime {
                num(&r["ep"]) != n
            } else {
                releases::number(&show, s(&r["title"])) != Some(n)
            }) || model::matches(
                "(?i)upscale|esrgan|extended|director.s.cut|补帧|插帧|画质增强|删减|加长|剪辑",
                s(&r["title"]),
            ) {
                continue;
            }
            let mut version = describe(
                &r,
                &current,
                if anime { "AniBT" } else { releases::label() },
            );
            if show["kind"] == "av" {
                version["title"] = json!(format!("私密视频 {}p", version["height"]));
            }
            let choice = id();
            records.push((choice.clone(),json!({"until":until,"movie":item,"url":r["url"],"version":version,"english":show["_english"]})));
            version["choice"] = json!(choice);
            options.push(version);
            if options.len() >= 150 {
                break;
            }
        }
        cache_choices(service, records);
        if !automatic {
            return Ok(json!({"current":current,"versions":options,"errors":errors}));
        }
        let Some(best) = best_version(&options, &current) else {
            return Ok(finish(
                st,
                k,
                if errors.is_empty() {
                    "未找到更优版本"
                } else {
                    "资源检查失败"
                },
                false,
            ));
        };
        if entries(&st["_upgrades"]).next().is_some() {
            st["_quality"]["later"][k] = json!(true);
            return Ok(json!({}));
        }
        for folder in [
            path.parent().unwrap().to_path_buf(),
            delivery::root("stage")?,
        ] {
            check_space(&folder, best["size"].as_u64().unwrap_or(0))?;
        }
        merge(
            &mut st["_quality"],
            json!({"active":label(item),"owner":k,"release":best["title"]}),
        );
        operate(
            service,
            st,
            &json!({"op":"download","choice":best["choice"],"_movie":item}),
        )?;
        return Ok(json!({"waiting":true}));
    }
    if op == "restore" && j.is_null() && !revision.is_null() && revision == b["tag"] {
        let tag = s(&revision);
        if !model::matches("^[a-zA-Z0-9_-]+$", tag) {
            return Err("无效备份");
        }
        let src = path.with_file_name(format!(".quality-{tag}.bak"));
        if identity(&src)? != rows(&st["_revisions"][k]).last().unwrap()["original"] {
            return Err("备份已变动，无法恢复");
        }
        let new = delivery::replace(
            &src,
            &path,
            &prior,
            &path.with_file_name(format!(".quality-{tag}.replaced")),
        )?;
        record(st, k, &prior, new, tag, true);
        return Ok(json!({"changed":true}));
    }
    if op == "download" && j.is_null() && st["live"] == true {
        let choice = service.choices.lock().unwrap()[s(&b["choice"])].clone();
        if choice["movie"] != *item || num(&choice["until"]) <= now() {
            return Err("版本选择已失效，请重新搜索");
        }
        let qb = Qb::connect(15)?;
        let job = json!({"movieId":k,"title":label(item),"n":n,"number":n,"version":choice["version"],"original":prior,"ref":item["ref"],"url":choice["url"],"english":choice["english"]});
        qb.submit(service, st, k, job, &qb.tasks()?)?;
        return Ok(json!({"current":current,"job":public(&st["_upgrades"][k])}));
    }
    if !j.is_object() || !automatic && op != "status" && b["tag"] != j["tag"] {
        return Err("任务已变化或调度已暂停，请刷新后重试");
    }
    let qb = Qb::connect(15)?;
    let t = update(&mut j, &qb.tasks()?)?;
    st["_upgrades"][k] = j.clone();
    if op == "cancel" || automatic && now() - num(&j["at"]) > 48 * 3600 {
        if let Some(t) = t {
            qb.action("delete", &t)?
        }
        if automatic {
            return Ok(finish(st, k, "下载超时，保留原版", false));
        }
        remove(&mut st["_upgrades"], k);
        remove(&mut st["_quality"]["manual"], k);
        return Ok(json!({"current":current,"restore":revision}));
    }
    if op == "status" {
        return Ok(json!({"current":current,"job":public(&j)}));
    }
    if j["original"] != prior || j["ref"] != item["ref"] {
        return Err("原电影已改变，请取消本次升级");
    }
    if j["state"] != "待核验" {
        if automatic {
            st["_quality"]["retry"][k] = json!(now() + 30);
            return Ok(json!({"waiting":true}));
        }
        return Err("下载尚未完成");
    }
    show["_english"] = j["english"].clone();
    j["n"] = json!(n);
    let (src, _) = delivery::candidate(&show, &j)?;
    if delivery::ext(&src) != delivery::ext(&path) {
        return Err("封装格式与原文件不同，请选择同格式版本");
    }
    let checked = identity(&src)?;
    let actual = probe(&src)?;
    safe(&current, &actual, item, &j, automatic)?;
    if op == "inspect" {
        st["_upgrades"][k]["checked"] = checked;
        return Ok(json!({"current":current,"job":public(&j),"actual":actual}));
    }
    verify_replacement(op, &j, &src, &checked)?;
    let tag = s(&j["tag"]);
    let new = delivery::replace(
        &src,
        &path,
        &prior,
        &path.with_file_name(format!(".quality-{tag}.bak")),
    )?;
    record(st, k, &prior, new, tag, false);
    if automatic {
        Ok(finish(st, k, "已升级", true))
    } else {
        Ok(json!({"changed":true}))
    }
}
fn label(item: &Value) -> String {
    if item["kind"] == "av" {
        "私密视频".into()
    } else if !s(&item["episode"]).is_empty() {
        format!(
            "{} · S{} E{}",
            s(&item["title"]),
            s(&item["season"]),
            s(&item["episode"])
        )
    } else {
        s(&item["title"]).to_owned()
    }
}
pub fn command(service: &Service, st: &mut Value, b: &Value) -> Result<Value> {
    let op = s(&b["op"]);
    if op == "plan" {
        return plan(st, b);
    }
    if matches!(op, "advance" | "upgrade" | "defer") && st["live"] != true {
        return Err("调度已暂停");
    }
    let k = if op == "defer" {
        s(&b["itemId"])
    } else {
        s(&b["_movie"]["itemId"])
    };
    if k.is_empty() {
        return Err("缺少影片编号");
    }
    match op {
        "defer" if b["busy"] == true => {
            st["_quality"]["retry"][k] = json!(now() + 600);
            Ok(json!({}))
        }
        "defer" => Ok(finish(st, k, "文件不可用", false)),
        "upgrade" => {
            if st["_upgrades"][k].is_null() {
                st["_quality"]["manual"][k] = json!(label(&b["_movie"]))
            }
            Ok(json!({"queued":true}))
        }
        "advance" => {
            if st["_upgrades"][k].is_null()
                && st["_quality"]["manual"][k].is_null()
                && !rows(&st["_quality"]["remaining"]).contains(&json!(k))
            {
                return Ok(json!({}));
            }
            match operate(service, st, b) {
                Ok(v) => Ok(v),
                Err(_) if st["_upgrades"][k].is_object() => {
                    st["_quality"]["retry"][k] = json!(now() + 300);
                    Ok(json!({"waiting":true}))
                }
                Err(_) => Ok(finish(st, k, "资源检查失败", false)),
            }
        }
        _ => operate(service, st, b),
    }
}

#[cfg(test)]
#[path = "../tests/unit/quality/tests.rs"]
mod tests;
