use super::{anime_episode, complete_episode};

#[cfg_attr(test, test)]
pub fn rejects_unbounded_or_unrelated_episode_ranges() {
    for (first, last, target) in [(0, 3, 1), (1, 3, 4), (1, 10000, 1)] {
        assert!(anime_episode(b"", 1, first, last, target).is_none());
    }
}

pub(crate) fn two_episodes(first: &str, second: &str) -> Vec<u8> {
    let mut files = String::new();
    for (name, len) in [
        (format!("{first}.mkv"), 1_048_576),
        (format!("{first}.ass"), 4096),
        (format!("{second}.mkv"), 1_234_567),
    ] {
        files.push_str(&format!("d6:lengthi{len}e4:pathl{}:{name}ee", name.len()));
    }
    format!("d4:infod5:filesl{files}e4:name4:Show12:piece lengthi4194304e6:pieces20:01234567890123456789ee").into_bytes()
}

#[cfg_attr(test, test)]
pub fn generic_packs_require_explicit_seasons_even_when_anime_ranges_are_valid() {
    let bracketed = two_episodes("Show [01]", "Show [02]");
    let selected = anime_episode(&bracketed, 1, 1, 2, 2).unwrap();
    assert_eq!(selected["path"], "Show/Show [02].mkv");
    assert!(complete_episode(&bracketed, 1, 2).is_none());
    assert!(anime_episode(&two_episodes("Show [01", "Show [02]"), 1, 1, 2, 1).is_none());
    assert!(complete_episode(&two_episodes("Show S02E01", "Show S01E02"), 2, 1).is_none());
}
