use super::{downloads, identity, movie, prefetch, quality_candidate, targets};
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
