use crate::{catalog, s, var};
use serde_json::{Value, json};
pub fn fixture() -> bool {
    var("MYMEDIA_TEST_GATEWAY") == "1"
}
pub fn discover(sources: crate::Sources, kind: &str, q: &str, season: i64) -> Value {
    assert_ne!(
        q, "__fail_test_worker__",
        "simulate a failed blocking provider"
    );
    if kind == "anime" {
        return json!([{"kind":"anime","title":q,"image":"","bgm":456,"total":12,"day":4,"enabled":true}]);
    }
    json!([{"kind":kind,"title":q,"originalTitle":"Test","image":"","ref":if kind=="series"{"tvmaze:456"}else{"wikidata:Q123"},"season":season,"year":2025,"enabled":true,"day":0,"bgm":0,"total":if kind=="series"{0}else{1},"source":catalog::label(sources, kind)}])
}
pub fn persons(kind: &str, q: &str) -> Value {
    if kind == "av" {
        return json!([{"name":q,"ref":"javdb:star1","hint":"DEMO-900"},{"name":q,"ref":"javdb:star2","hint":"DEMO-101"}]);
    }
    let prefix = if kind == "movie" {
        "wikidata:Q"
    } else {
        "tvmaze:"
    };
    json!([{"name":q,"ref":format!("{prefix}700"),"hint":"代表作《山间》"},{"name":q,"ref":format!("{prefix}701"),"hint":"代表作《北岸来信》《归途》"}])
}
pub fn works(kind: &str, refresh: bool) -> Vec<Value> {
    let mut data = match kind {
        "av" => vec![
            json!({"kind":kind,"ref":"av:DEMO-101","title":"DEMO-101"}),
            json!({"kind":kind,"ref":"av:DEMO-102","title":"DEMO-102"}),
        ],
        "series" => (1..=2)
            .map(
                |sn| json!({"kind":kind,"ref":"tvmaze:801","title":"归途","season":sn,"year":2025}),
            )
            .collect(),
        _ => vec![
            json!({"kind":kind,"ref":"wikidata:Q801","title":"北岸来信","year":2025}),
            json!({"kind":kind,"ref":"wikidata:Q802","title":"冬日来客","year":2026}),
        ],
    };
    if !refresh {
        data.truncate(1)
    }
    data
}
pub fn releases(v: &Value) -> Vec<Value> {
    let titles = match s(&v["kind"]) {
        "movie" => vec!["Test (2025) 1080p".into(), "Test (1990) 1080p".into()],
        "series" => (1..=3)
            .map(|n| format!("Test S{:02}E{n:02} 1080p", crate::num(&v["season"])))
            .collect(),
        _ => vec![s(&v["title"]).into()],
    };
    titles
        .into_iter()
        .map(|t| json!({"title":t,"url":"test-only"}))
        .collect()
}
