use super::readiness::{self, Evidence};
use super::{downloads, identity, movie, prefetch, quality_candidate, targets};
use serde_json::Value;
use serde_json::json;
#[test]
fn accepts_only_unambiguous_imports() {
    let mut show = json!({"kind":"anime","bgm":0,"title":"A [tmdbid=42]","season":2});
    let key = identity(&show);
    assert_eq!(prefetch(&show).unwrap().provider, "tmdb");
    show["title"] = json!("A [tmdbid=42][tmdbid=43]");
    assert_ne!(identity(&show), key);
    assert!(prefetch(&show).is_none());
    show["bgm"] = json!(55);
    assert_eq!(prefetch(&show).unwrap().id, "55");
}
#[test]
fn anime_receipts_use_the_resolved_episode_even_for_a_single_special() {
    let mut state = json!({"shows":{"show":{"kind":"anime","season":0,"bgm":42,
        "total":1,"start":35,"end":35}},
        "jobs":{"tag":{"tag":"tag","key":"show","state":"完成","n":35}}});
    let proof = json!([1, 2, 3, 4]);
    let job = readiness::delivery(&state, "tag", &proof).unwrap();
    assert_eq!(job.kind, "series");
    assert_eq!(job.episode, Some((0, 35)));
    state["jobs"]["tag"]["n"] = json!(1);
    assert!(readiness::delivery(&state, "tag", &proof).is_none());
    state["shows"]["show"]["kind"] = json!("series");
    assert!(readiness::delivery(&state, "tag", &proof).is_none());
    state["shows"]["show"] = json!({"kind":"anime","season":2});
    assert_eq!(
        readiness::delivery(&state, "tag", &proof).unwrap().episode,
        Some((2, 1))
    );
}

#[test]
fn specials_keep_their_season_and_source() {
    let mut item =
        json!({"kind":"anime","ref":"bangumi:42","episode":"4","season":"00","genres":"Animation"});
    assert!(quality_candidate(&mut item).is_some());
    assert_eq!(item["animated"], true);
    assert!(item.get("genres").is_none());
    item["kind"] = json!("movie");
    assert!(quality_candidate(&mut item).is_none());
}

#[test]
fn only_active_transfers_supply_targets() {
    let jobs = downloads(&json!({
      "a":{"state":"下载中","key":"show","n":2},
      "b":{"state":"forcedDL","key":"film"},
      "c":{"state":"downloading","key":"show","progress":1.0,"n":4},
      "d":{"state":"pausedDL","key":"show","n":5}
    }));
    assert_eq!(
        targets("anime", jobs.get("show"))
            .into_keys()
            .collect::<Vec<_>>(),
        [2]
    );
    assert_eq!(targets("movie", jobs.get("film"))[&0], "b");
    assert!(targets("series", jobs.get("film")).is_empty());
}

#[test]
fn respects_kind_and_release_status() {
    let mut item = json!({"kind":"movie","ref":"tmdb:10","episode":"","key":"tmdb:10","date":"2020-01-02","title":" Film ","future":false,"versions":[]});
    assert_eq!(prefetch(&item).unwrap().season, 0);
    assert_eq!(movie(&item).unwrap()["title"], "Film");
    assert!(quality_candidate(&mut item).is_some());
    item["future"] = json!(true);
    assert!(movie(&item).is_none());
    item["ref"] = json!("tvmaze:10");
    assert!(prefetch(&item).is_none());
    item["kind"] = json!("series");
    item["season"] = json!(1000);
    assert!(prefetch(&item).is_none());
    item["kind"] = json!("other");
    assert!(prefetch(&item).is_none());
}

#[test]
fn rejects_incomplete_work_and_malformed_transfer_records() {
    assert!(downloads(&json!({"a":{"state":"downloading"}})).is_empty());
    for show in [
        json!({}),
        json!({"kind":"anime"}),
        json!({"kind":"anime","title":"no id"}),
        json!({"kind":"anime","title":"[tmdbid=0]"}),
        json!({"kind":"movie"}),
        json!({"kind":"movie","ref":"bad"}),
    ] {
        assert!(prefetch(&show).is_none());
    }
    let film = json!({"key":"tmdb:1","title":"A","date":"2026-01-02","future":false,"versions":[]});
    for (key, bad) in [
        ("title", json!("")),
        ("key", json!("tmdb:bad")),
        ("key", json!("tmdb:0")),
        ("versions", json!(["owned"])),
        ("date", json!("unknown")),
    ] {
        let mut value = film.clone();
        value[key] = bad;
        assert!(movie(&value).is_none());
    }
    for (season, episode, id) in [
        ("", "1", "tvmaze:42"),
        ("0", "10000", "tmdb:1"),
        ("1", "1", "bangumi:1"),
        ("1", "1", "tmdb:"),
    ] {
        let mut item = json!({"kind":"series","episode":episode,"season":season,"ref":id});
        assert!(quality_candidate(&mut item).is_none());
    }
}

#[test]
fn delivery_requires_current_link_and_audio() {
    let mut v = json!({"kind":"movie","retired":false,"held":false,"problem":"","present":true,"mounted":true,"linked":true,
        "codec":"h264","width":10,"height":10,"duration":1.5,"audio":[""]});
    super::readiness::prepare(&mut v);
    assert_eq!(v["available"], true);
    assert_eq!(v["video"], true);
    assert_eq!(v["audio"], false);
    v["linked"] = json!(false);
    super::readiness::prepare(&mut v);
    assert_eq!(v["available"], false);
}

#[test]
fn checks_only_new_healthy_replacements_and_exact_backups() {
    assert!(super::check_upgrade(true, "", false));
    assert!(!super::check_upgrade(true, "", true));
    assert!(!super::check_upgrade(false, "", false));
    assert!(super::upgrade_backup(
        ".quality-upgrade-0123456789abcdef0123456789abcdef.replaced"
    ));
    assert!(!super::upgrade_backup(
        ".quality-upgrade-0123456789abcdef.bak"
    ));
}

#[test]
fn movie_uses_release_year_and_series_fallback_and_blocks_legacy_subscriptions() {
    let mut movie = json!({"kind":"movie","ref":"tmdb:1","episode":"","title":null,
        "series":"Film","date":"2000-01","year":"1999","genres":"animation"});
    assert!(super::prepare_movie(&mut movie).is_some());
    assert_eq!(movie["title"], "Film");
    assert_eq!(movie["year"], "2000");
    assert_eq!(movie["animated"], true);
    assert!(super::reject_legacy(&movie).is_none());
    assert!(super::reject_legacy(&json!({"show":{"kind":"av"}})).is_some());
}

#[test]
fn delivery_receipts_require_the_same_relative_path_and_published_file() {
    let path = "99.9 -刑事专业律师-/Season 02/99.9 -刑事专业律师- S02E01.mkv";
    let proof = super::path_receipt(path, 12, 34, 56, 78);
    assert_eq!(
        super::history_key(&json!([12, 34, 56_000_000_078_i64])).as_deref(),
        super::path_key("1:12:34:56:78:90:10")
    );
    assert!(super::history_key(&json!([12, 34])).is_none());
    assert!(super::delivered(
        path,
        "1:12:34:56:78:90:10",
        proof.as_bytes()
    ));
    assert!(!super::delivered(
        "other",
        "1:12:34:56:78:90:10",
        proof.as_bytes()
    ));
    for wrong in ["", "1:12", "1:13:34:56:78:90:10", "1:12:34:57:78:90:10"] {
        assert!(!super::delivered(path, wrong, proof.as_bytes()));
    }
}

#[test]
fn live_preparation_uses_enabled_shows_and_active_transfers() {
    let show = json!({"kind":"series","enabled":true,"season":1,"ref":"tmdb:2"});
    let mut state = json!({"live":true,"shows":{"tv":show,"off":{"enabled":false}},
        "items":[{"id":"tv"},{"id":"off"}],"jobs":{"x":{"key":"tv","state":"downloading","n":3}}});
    super::annotate(&mut state, true, |key, id, active| {
        assert_eq!(key, "tv");
        assert_eq!(id, identity(&show));
        assert_eq!(active.unwrap()["x"], Some(3));
        Some(super::preparation(json!({}), &[(3, "ready")]))
    });
    assert_eq!(state["items"][0]["preparation"]["episode"], 3);
    assert!(state["items"][1].get("preparation").is_none());
    for mut unavailable in [json!({"preview":true}), json!(null), json!({"live":false})] {
        super::annotate(&mut unavailable, true, |_, _, _| panic!());
    }
    assert_eq!(super::preparation(json!({}), &[]), json!({}));
    assert_eq!(
        super::preparation(json!({}), &[(3, "a"), (4, "b")])["subtitles"],
        "第 3 集 · a；第 4 集 · b"
    );
    assert!(super::preparation_priority(true, "av") < super::preparation_priority(false, "series"));
    assert!(!super::quality_scope(true, false));
    let hints = super::removal_hints(json!({}), "1:2:3:4:5:6:7", Some("1"), Some("2"));
    assert_eq!(
        hints,
        json!({"prefix":"1:2:3:4:5:","tmdb":"1","bangumi":"2"})
    );
    let mut movie = json!({"kind":"movie","ref":"tmdb:2","episode":"","year":"2026"});
    super::prepare_movie(&mut movie).unwrap();
    assert_eq!(movie["year"], "2026");
    movie["title"] = json!("Keep title");
    super::prepare_movie(&mut movie).unwrap();
    assert_eq!(movie["title"], "Keep title");
    let empty = super::removal_hints(json!({}), "invalid", None, None);
    assert_eq!(empty, json!({"prefix":""}));
}

fn delivered_state() -> Value {
    json!({"shows":{"film":{"kind":"movie"}},"items":[{"id":"film"}],"jobs":{
        "tag":{"tag":"tag","key":"film","state":"完成"}
    }})
}

#[test]
fn rejects_stale_receipts_and_limits_history_by_recency() {
    let mut state = delivered_state();
    let proof = json!([1, 2, 3, -1]);
    for bad in [json!([]), json!([1, 0, 3, 4]), json!([1, 2, 0, 4])] {
        assert!(readiness::delivery(&state, "tag", &bad).is_none());
    }
    assert!(readiness::delivery(&state, "missing", &proof).is_none());
    state["jobs"]["tag"]["kind"] = json!("series");
    assert!(readiness::delivery(&state, "tag", &proof).is_none());
    state["shows"]["film"] = json!({"kind":"series","season":1});
    state["jobs"]["tag"]["n"] = json!(0);
    assert!(readiness::delivery(&state, "tag", &proof).is_none());
    state["jobs"]["tag"]["n"] = json!(2);
    let job = readiness::delivery(&state, "tag", &proof).unwrap();
    assert_eq!(job.episode, Some((1, 2)));
    assert_eq!(job.prefix, "1:2:3:-1:999999999:");
    let mut receipts = json!({});
    for i in 0..=readiness::BATCH {
        let tag = i.to_string();
        state["jobs"][&tag] = json!({"tag":tag,"key":"film","n":2,"state":"完成","at":i});
        receipts[&tag] = proof.clone();
    }
    let latest = readiness::latest(&state, &receipts);
    assert_eq!(latest.len(), readiness::BATCH);
    assert!(latest.iter().all(|job| job.tag != "0"));
    state["shows"]["film"]["kind"] = json!("other");
    assert!(readiness::delivery(&state, "1", &proof).is_none());
}

fn media() -> Value {
    let mut v = json!({"index":0,"path":"/private","fingerprint":"private","item_id":"id","poster":"cover",
        "kind":"movie","season":"1","episode":"2","language":"zh","target":true,
        "labels":{"title":"作品"},"translating":false,"scrape":"done",
        "retired":false,"held":false,"problem":"","present":true,"mounted":true,"linked":true,
        "attempt":"已完成","codec":"hevc","width":1,"height":2,"duration":3,"audio":["aac"]});
    readiness::prepare(&mut v);
    v
}

fn evidence(v: Value) -> Evidence {
    let mut e: Evidence = serde_json::from_value(v).unwrap();
    e.assess_text("zh", |_, _, _| true);
    e
}

#[test]
fn publishes_only_unambiguous_verified_delivery_details() {
    let mut state = delivered_state();
    let jobs = readiness::latest(&state, &json!({"tag":[1,2,3,4]}));
    readiness::apply(&mut state, &jobs, None, |_| true);
    assert_eq!(state["jobs"]["tag"]["readiness"]["stage"], "unavailable");
    for matches in [vec![], vec![evidence(media()), evidence(media())]] {
        readiness::apply(&mut state, &jobs, Some(&[matches]), |_| true);
        assert_eq!(
            state["jobs"]["tag"]["readiness"]["stage"],
            "awaiting_catalog"
        );
        assert!(state["jobs"]["tag"].get("movieId").is_none());
    }
    let mut item = evidence(media());
    assert!(item.needs_file_check());
    item.unavailable();
    assert!(!item.needs_file_check());
    readiness::apply(&mut state, &jobs, Some(&[vec![item]]), |_| true);
    assert!(state["items"][0].get("image").is_none());
    assert!(state["jobs"]["tag"].get("movieId").is_none());
    assert_eq!(state["jobs"]["tag"]["readiness"]["stage"], "media");
    readiness::apply(&mut state, &jobs, Some(&[vec![evidence(media())]]), |v| {
        v == "cover"
    });
    assert_eq!(state["jobs"]["tag"]["movieId"], "id");
    assert_eq!(state["items"][0]["image"], "cover");
    assert_eq!(state["jobs"]["tag"]["readiness"]["ready"], true);
    assert!(!state.to_string().contains("private"));
    state.as_object_mut().unwrap().remove("items");
    readiness::apply(&mut state, &jobs, None, |_| true);
    assert!(state.get("items").is_none());
}

#[test]
fn explains_missing_metadata_and_subtitles_without_exposing_paths() {
    let mut job = readiness::delivery(&delivered_state(), "tag", &json!([1, 2, 3, 4])).unwrap();
    for (key, value, stage) in [
        ("kind", json!("av"), "awaiting_catalog"),
        ("organizing", json!(true), "organizing"),
        ("video", json!(false), "media"),
        ("audio", json!(false), "media"),
        ("available", json!(false), "media"),
        ("target", json!(false), "subtitles"),
    ] {
        let mut v = media();
        v[key] = value;
        assert_eq!(evidence(v).check(&job)["stage"], stage);
    }
    for status in [
        "paused",
        "cancelled",
        "failed",
        "running",
        "missing",
        "episode",
        "unconfirmed",
        "unknown",
    ] {
        let mut v = media();
        v["scrape"] = json!(status);
        assert_eq!(evidence(v).check(&job)["stage"], "metadata");
    }
    for status in [
        "retrying",
        "failed",
        "paused",
        "cancelled",
        "running",
        "queued",
    ] {
        let mut v = media();
        v["subtitles"] = json!(status);
        assert_eq!(evidence(v.clone()).check(&job)["stage"], "subtitles");
        if !matches!(status, "paused" | "cancelled") {
            v["translating"] = json!(true);
            assert_eq!(evidence(v).check(&job)["stage"], "translation");
        }
    }
    let mut untranslated: Evidence = serde_json::from_value(media()).unwrap();
    assert_eq!(untranslated.check(&job)["stage"], "subtitles");
    untranslated.assess_text("zh", |_, _, _| false);
    assert_eq!(untranslated.check(&job)["stage"], "translation");
    let mut v = media();
    v["kind"] = json!("series");
    job.kind = "series".into();
    job.episode = Some((1, 3));
    assert_eq!(evidence(v).check(&job)["stage"], "metadata");
    let mut private = media();
    private["library_provider"] = json!("av");
    readiness::prepare(&mut private);
    assert_eq!(private["kind"], "av");
}
