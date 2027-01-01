//! A single read with all inputs supplied by the caller. No jobs or durable state.
use crate::{
    Result, Sources, anime, archive, catalog, feeds, network, people, releases, season_packs,
    torrent,
};
use base64::{Engine, engine::general_purpose::STANDARD};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::collections::BTreeSet;

#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub enum Query {
    Labels,
    Weekly,
    Calendar(Value, Vec<Value>),
    Episodes(i64, bool),
    Original(Value),
    Seasons(String),
    Season(Value),
    EpisodeNames(Value),
    People(String, String),
    Credits(Value, bool, Value),
    Personal(Value),
    Feeds(Option<Value>, Value),
    FeedReport(Option<Value>, Value),
    Resources(String, Value),
    Quality(Value, i64, i64),
    Pack(Value),
    Alternative(Value, i64, BTreeSet<String>),
    Archive(Value),
    ArchiveTorrent(String),
    Torrent(String),
    Payload(String),
}

impl Query {
    pub fn run(self, sources: Sources) -> Result<Value> {
        Ok(match self {
            Self::Labels => json!(
                ["movie", "series"]
                    .map(|kind| { format!("{} · {}", catalog::label(kind), releases::INDEX) })
            ),
            Self::Weekly => json!(anime::weekly()),
            Self::Calendar(body, weekly) => {
                catalog::discover_with_calendar(sources, &body, &|| weekly.clone())?
            }
            Self::Episodes(id, renew) => json!(anime::episodes(sources, id, renew)?),
            Self::Original(body) => catalog::original(sources, &body)?,
            Self::Seasons(reference) => json!(catalog::seasons(sources, &reference)?),
            Self::Season(show) => json!(catalog::season(sources, &show)?),
            Self::EpisodeNames(show) => json!(catalog::episode_names(sources, &show)?),
            Self::People(kind, q) => people::search(sources, &kind, &q)?,
            Self::Credits(rule, refresh, mut aliases) => {
                let data = people::credits(sources, &rule, refresh, &mut aliases)?;
                json!((data, aliases))
            }
            Self::Personal(params) => json!(feeds::personal(&params)?),
            Self::Feeds(personal, show) => json!(feeds::releases(personal.as_ref(), &show)),
            Self::FeedReport(personal, show) => json!(feeds::feed_report(personal.as_ref(), &show)),
            Self::Resources(mode, mut show) => {
                let data = releases::search(sources, &mode, &mut show)?;
                json!((data, &show["_english"]))
            }
            Self::Quality(release, season, n) => json!(feeds::quality_episode(release, season, n)?),
            Self::Pack(show) => json!(season_packs::search(sources, &show)?),
            Self::Alternative(show, id, excluded) => {
                json!(season_packs::backup::search(&show, id, excluded)?)
            }
            Self::Archive(show) => json!(archive::search(&show)?),
            Self::ArchiveTorrent(url) => {
                json!(STANDARD.encode(archive::torrent(&json!({"url":url}))?))
            }
            Self::Torrent(input) => feeds::torrent(&input)?,
            Self::Payload(url) => {
                let raw = network::public_feed(&url)?;
                torrent::torrent_hash(&raw).ok_or("种子内容无效")?;
                json!(STANDARD.encode(raw))
            }
        })
    }
}
