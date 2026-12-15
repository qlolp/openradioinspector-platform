//! Packaged offline operator guide served from an explicit install root.
//!
//! Unlike embedded `/modern` and `/static` assets, the guide (HTML + screenshots)
//! is staged beside the package and must not be read through arbitrary paths.
use axum::{
    body::Body,
    http::{StatusCode, header},
    response::Response,
};
use std::path::{Component, Path, PathBuf};

const PREFIX: &str = "/operator-guide";

pub(crate) fn is_guide_request(path: &str) -> bool {
    path == PREFIX || path == format!("{PREFIX}/") || path.starts_with(&format!("{PREFIX}/"))
}

pub(crate) fn contains(path: &str) -> bool {
    is_guide_request(path)
}

fn mime(name: &str) -> Option<&'static str> {
    match name.rsplit('.').next() {
        Some("html" | "htm") => Some("text/html; charset=utf-8"),
        Some("css") => Some("text/css; charset=utf-8"),
        Some("js") => Some("text/javascript; charset=utf-8"),
        Some("json") => Some("application/json; charset=utf-8"),
        Some("png") => Some("image/png"),
        Some("svg") => Some("image/svg+xml"),
        Some("txt") => Some("text/plain; charset=utf-8"),
        _ => None,
    }
}

fn relative_name(path: &str) -> Option<String> {
    if path == PREFIX || path == format!("{PREFIX}/") {
        return Some("index.html".into());
    }
    let rest = path.strip_prefix(&format!("{PREFIX}/"))?;
    if rest.is_empty() {
        return Some("index.html".into());
    }
    let decoded = percent_decode(rest)?;
    if decoded.contains('\0') || decoded.contains('\\') {
        return None;
    }
    let candidate = Path::new(&decoded);
    if candidate
        .components()
        .any(|part| !matches!(part, Component::Normal(_)))
    {
        return None;
    }
    let normalized = candidate
        .components()
        .map(|part| match part {
            Component::Normal(value) => value.to_str(),
            _ => None,
        })
        .collect::<Option<Vec<_>>>()?
        .join("/");
    if normalized.is_empty() || normalized.len() > 256 {
        return None;
    }
    Some(normalized)
}

fn percent_decode(input: &str) -> Option<String> {
    let bytes = input.as_bytes();
    let mut out = Vec::with_capacity(bytes.len());
    let mut index = 0;
    while index < bytes.len() {
        match bytes[index] {
            b'%' if index + 2 < bytes.len() => {
                let hi = from_hex(bytes[index + 1])?;
                let lo = from_hex(bytes[index + 2])?;
                out.push((hi << 4) | lo);
                index += 3;
            }
            b'+' => {
                out.push(b' ');
                index += 1;
            }
            value => {
                out.push(value);
                index += 1;
            }
        }
    }
    String::from_utf8(out).ok()
}

fn from_hex(byte: u8) -> Option<u8> {
    match byte {
        b'0'..=b'9' => Some(byte - b'0'),
        b'a'..=b'f' => Some(byte - b'a' + 10),
        b'A'..=b'F' => Some(byte - b'A' + 10),
        _ => None,
    }
}

fn rejection(message: &'static str, status: StatusCode) -> Response {
    Response::builder()
        .status(status)
        .header(header::CONTENT_TYPE, "text/plain; charset=utf-8")
        .header(header::CACHE_CONTROL, "no-store")
        .header("X-Content-Type-Options", "nosniff")
        .body(Body::from(message))
        .expect("guide rejection headers")
}

fn missing() -> Response {
    rejection(
        "Offline operator guide is not installed beside this node; open the packaged operator-guide/index.html or docs/operator-guide from the source tree.",
        StatusCode::SERVICE_UNAVAILABLE,
    )
}

fn resolve_file(root: &Path, relative: &str) -> Option<PathBuf> {
    let root = root.canonicalize().ok()?;
    if !root.is_dir() {
        return None;
    }
    let candidate = root.join(relative);
    let file = candidate.canonicalize().ok()?;
    if !file.starts_with(&root) || !file.is_file() {
        return None;
    }
    Some(file)
}

pub(crate) fn response(root: Option<&Path>, path: &str) -> Option<Response> {
    if !is_guide_request(path) {
        return None;
    }
    let Some(relative) = relative_name(path) else {
        return Some(rejection("Operator guide path rejected", StatusCode::NOT_FOUND));
    };
    let Some(root) = root else {
        return Some(missing());
    };
    let Some(file) = resolve_file(root, &relative) else {
        return Some(rejection("Operator guide file not found", StatusCode::NOT_FOUND));
    };
    let name = file.file_name().and_then(|value| value.to_str());
    let Some(mime) = name.and_then(mime) else {
        return Some(rejection("Unsupported operator guide media type", StatusCode::NOT_FOUND));
    };
    let bytes = std::fs::read(&file).ok()?;
    Some(
        Response::builder()
            .status(StatusCode::OK)
            .header(header::CONTENT_TYPE, mime)
            .header(header::CONTENT_LENGTH, bytes.len())
            .header(header::CACHE_CONTROL, "no-store")
            .header("X-Content-Type-Options", "nosniff")
            .body(Body::from(bytes))
            .expect("guide asset headers"),
    )
}

/// Resolve the packaged or explicitly configured guide root.
pub fn discover(explicit: Option<PathBuf>) -> Option<PathBuf> {
    if let Some(path) = explicit {
        return validate_root(path);
    }
    if let Some(path) = std::env::var_os("ORI_OPERATOR_GUIDE") {
        return validate_root(PathBuf::from(path));
    }
    const PACKAGED: &[&str] = &[
        "/usr/share/doc/openradioinspector-pi-rc/operator-guide",
        "/usr/share/doc/openradioinspector-linux/operator-guide",
        "/usr/share/doc/openradioinspector-pi/operator-guide",
    ];
    for candidate in PACKAGED {
        if let Some(path) = validate_root(PathBuf::from(candidate)) {
            return Some(path);
        }
    }
    None
}

fn validate_root(path: PathBuf) -> Option<PathBuf> {
    let root = path.canonicalize().ok()?;
    if (root.join("index.html")).is_file() {
        Some(root)
    } else {
        None
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs;

    #[test]
    fn rejects_traversal_and_serves_index() {
        let directory = tempfile::tempdir().unwrap();
        let root = directory.path().join("operator-guide");
        fs::create_dir_all(root.join("images")).unwrap();
        fs::write(root.join("index.html"), b"<html>guide</html>").unwrap();
        fs::write(root.join("images/shot.png"), b"png").unwrap();
        fs::write(directory.path().join("secret.txt"), b"nope").unwrap();

        assert!(contains("/operator-guide/"));
        let index = response(Some(&root), "/operator-guide/").unwrap();
        assert_eq!(index.status(), StatusCode::OK);

        let image = response(Some(&root), "/operator-guide/images/shot.png").unwrap();
        assert_eq!(image.status(), StatusCode::OK);

        for path in [
            "/operator-guide/../secret.txt",
            "/operator-guide/%2e%2e/secret.txt",
            "/operator-guide/images/../../secret.txt",
        ] {
            let rejected = response(Some(&root), path).unwrap();
            assert_eq!(rejected.status(), StatusCode::NOT_FOUND, "{path}");
        }

        let missing_root = response(None, "/operator-guide/").unwrap();
        assert_eq!(missing_root.status(), StatusCode::SERVICE_UNAVAILABLE);
    }

    #[test]
    fn discover_returns_none_for_missing_or_incomplete_root() {
        let directory = tempfile::tempdir().unwrap();
        assert!(discover(Some(directory.path().join("absent"))).is_none());
        let empty = directory.path().join("empty-guide");
        fs::create_dir_all(&empty).unwrap();
        assert!(discover(Some(empty)).is_none());
        let complete = directory.path().join("complete-guide");
        fs::create_dir_all(&complete).unwrap();
        fs::write(complete.join("index.html"), b"<html>ok</html>").unwrap();
        assert_eq!(
            discover(Some(complete.clone())).as_deref(),
            Some(complete.canonicalize().unwrap().as_path())
        );
    }
}
