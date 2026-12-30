use super::anime_episode;

#[cfg_attr(test, test)]
pub fn rejects_unbounded_or_unrelated_episode_ranges() {
    for (first, last, target) in [(0, 3, 1), (1, 3, 4), (1, 10000, 1)] {
        assert!(anime_episode(b"", 1, first, last, target).is_none());
    }
}
