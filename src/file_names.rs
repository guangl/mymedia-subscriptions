use std::path::Path;
pub fn ext(p: &Path) -> String {
    p.extension()
        .unwrap_or_default()
        .to_string_lossy()
        .to_ascii_lowercase()
}
pub fn video(path: &Path) -> bool {
    matches!(
        ext(path).as_str(),
        "mkv" | "mp4" | "mov" | "m4v" | "ts" | "avi" | "webm"
    )
}
pub fn stem(p: &Path) -> String {
    p.file_stem()
        .unwrap_or_default()
        .to_string_lossy()
        .into_owned()
}
