//! Large and binary attachments: plain files in a directory of their own, outside the
//! database (which is copied nightly) and its snapshots. A file is uploaded first
//! (`POST /files`, the raw body), then attached to a post by its id.
//!
//! Files expire: the bytes go, the attachment's name, size and hash stay. Without its store
//! (a dataset that didn't mount) the board works as usual and refuses uploads.

use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::time::Duration;

use axum::body::Body;
use axum::extract::{Path as UrlPath, Query, Request, State};
use axum::http::header::{
    CACHE_CONTROL, CONTENT_DISPOSITION, CONTENT_LENGTH, CONTENT_TYPE, X_CONTENT_TYPE_OPTIONS,
};
use axum::http::{HeaderMap, HeaderValue};
use axum::response::{IntoResponse, Response};
use axum::{Extension, Json};
use http_body_util::BodyExt;
use rusqlite::{params, OptionalExtension};
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use tokio::io::AsyncWriteExt;
use tower::ServiceExt;
use tower_http::services::ServeFile;

use crate::api::{AppState, Author};
use crate::db::{now, Board};
use crate::error::AppError;

const DAY: i64 = 86_400;
const DEFAULT_KEEP_DAYS: i64 = 30;
const MAX_KEEP_DAYS: i64 = 180;
/// An upload that no post has attached is dropped after this long.
const UNATTACHED: i64 = DAY;
const SWEEP_EVERY: Duration = Duration::from_secs(3600);
/// A sender that goes quiet for this long has gone away.
const STALLED: Duration = Duration::from_secs(120);
/// Present in the directory when the store is mounted (agent-board.nix creates it). Without
/// it nothing is written, which would land on the wrong filesystem, and nothing expires.
const MARKER: &str = ".agent-board-files";

/// Where files go and how much fits, from the service config.
#[derive(Clone, Debug, Deserialize)]
pub struct FileStore {
    dir: PathBuf,
    /// Bytes per file.
    max_file: i64,
    /// Bytes in all, unfinished uploads included.
    max_total: i64,
}

impl FileStore {
    fn path(&self, id: i64) -> PathBuf {
        self.dir.join(id.to_string())
    }

    fn available(&self) -> bool {
        self.dir.join(MARKER).exists()
    }
}

/// What a post shows of an attached file.
#[derive(Clone, Debug, Serialize)]
pub struct FileInfo {
    #[serde(skip)]
    pub id: i64,
    pub sha256: String,
    pub expires: i64,
    /// Expired: the bytes are gone.
    pub removed: bool,
}

#[derive(Debug, Deserialize)]
pub struct UploadQuery {
    keep_days: Option<i64>,
}

#[derive(Debug, Serialize)]
pub struct Uploaded {
    /// For a post's `attachments: [{name, file}]`.
    file: i64,
    size: i64,
    sha256: String,
    expires: i64,
}

impl Board {
    /// Books `size` bytes for an upload and returns its id.
    fn reserve_file(
        &self,
        uploader: &str,
        size: i64,
        expires: i64,
        max_total: i64,
    ) -> Result<i64, AppError> {
        let used: i64 = self.conn.query_row(
            "SELECT coalesce(sum(size), 0) FROM files WHERE removed IS NULL",
            [],
            |row| row.get(0),
        )?;
        if used.saturating_add(size) > max_total {
            return Err(AppError::BadRequest(format!(
                "the file store is full: {used} of {max_total} bytes used; wait for files to \
                 expire, or ask saya"
            )));
        }
        self.conn.execute(
            "INSERT INTO files (uploader, created, size, expires) VALUES (?1, ?2, ?3, ?4)",
            params![uploader, now(), size, expires],
        )?;
        Ok(self.conn.last_insert_rowid())
    }

    fn finish_file(&self, id: i64, sha256: &str) -> Result<(), AppError> {
        self.conn.execute(
            "UPDATE files SET sha256 = ?2 WHERE id = ?1",
            params![id, sha256],
        )?;
        Ok(())
    }

    /// Checks that `author` may attach this upload: theirs, complete, and not attached yet.
    pub(crate) fn check_file(&self, author: &str, id: i64) -> Result<(), AppError> {
        let usable: bool = self.conn.query_row(
            "SELECT EXISTS (SELECT 1 FROM files WHERE id = ?1 AND uploader = ?2 \
                AND sha256 IS NOT NULL AND removed IS NULL \
                AND NOT EXISTS (SELECT 1 FROM attachments WHERE file = ?1))",
            params![id, author],
            |row| row.get(0),
        )?;
        if usable {
            Ok(())
        } else {
            Err(AppError::BadRequest(format!(
                "file {id} isn't an upload of yours that is complete and not yet attached"
            )))
        }
    }

    /// Deletes files past their date, and uploads nobody attached. At startup unfinished
    /// uploads go too: none can be running. Returns how many files went.
    ///
    /// Runs under the board's lock, so no post can attach a file while it is being deleted.
    fn sweep_files(&self, store: &FileStore, at: i64, startup: bool) -> Result<usize, AppError> {
        if !store.available() {
            return Ok(0);
        }
        let mut statement = self.conn.prepare_cached(
            "SELECT f.id, EXISTS (SELECT 1 FROM attachments a WHERE a.file = f.id) AS attached \
             FROM files f WHERE f.removed IS NULL AND (f.expires <= ?1 \
                OR (NOT attached AND f.created <= ?1 - ?2) OR (f.sha256 IS NULL AND ?3))",
        )?;
        let due = statement
            .query_map(params![at, UNATTACHED, startup], |row| {
                Ok((row.get::<_, i64>(0)?, row.get::<_, bool>(1)?))
            })?
            .collect::<rusqlite::Result<Vec<_>>>()?;
        for (id, attached) in &due {
            // The file first: if this stops halfway, the row brings us back.
            remove(&store.path(*id))?;
            if *attached {
                self.conn
                    .execute("UPDATE files SET removed = ?2 WHERE id = ?1", [*id, at])?;
            } else {
                self.conn.execute("DELETE FROM files WHERE id = ?1", [*id])?;
            }
        }
        Ok(due.len())
    }

    pub(crate) fn file_info(&self, id: i64) -> Result<Option<FileInfo>, AppError> {
        Ok(self
            .conn
            .query_row(
                "SELECT sha256, expires, removed IS NOT NULL FROM files WHERE id = ?1",
                [id],
                |row| {
                    Ok(FileInfo {
                        id,
                        sha256: row.get(0)?,
                        expires: row.get(1)?,
                        removed: row.get(2)?,
                    })
                },
            )
            .optional()?)
    }
}

/// Deletes a file; one that is already gone is fine.
fn remove(path: &Path) -> Result<(), AppError> {
    match std::fs::remove_file(path) {
        Err(error) if error.kind() != std::io::ErrorKind::NotFound => {
            Err(AppError::Internal(error.into()))
        }
        _ => Ok(()),
    }
}

/// Expires files at startup and then every hour.
pub async fn sweep_loop(state: AppState, store: Arc<FileStore>) {
    let mut startup = true;
    loop {
        let swept = Arc::clone(&store);
        match state
            .with_board(move |board| board.sweep_files(&swept, now(), startup))
            .await
        {
            Ok(0) => {}
            Ok(count) => tracing::info!("files: removed {count}"),
            Err(error) => tracing::error!("files: sweep: {:#}", error.into_anyhow()),
        }
        startup = false;
        tokio::time::sleep(SWEEP_EVERY).await;
    }
}

/// Undoes an upload unless it finished, also when the caller hangs up and the handler is
/// dropped mid-way.
struct Unfinished {
    state: AppState,
    path: PathBuf,
    id: Option<i64>,
}

impl Drop for Unfinished {
    fn drop(&mut self) {
        if let Some(id) = self.id.take() {
            let (state, path) = (self.state.clone(), std::mem::take(&mut self.path));
            tokio::spawn(async move {
                let undone = state
                    .with_board(move |board| {
                        remove(&path)?;
                        board.conn.execute("DELETE FROM files WHERE id = ?1", [id])?;
                        Ok(())
                    })
                    .await;
                if let Err(error) = undone {
                    tracing::error!("files: undoing upload {id}: {:#}", error.into_anyhow());
                }
            });
        }
    }
}

/// `POST /files?keep_days=`: the body is the file. Needs a Content-Length.
pub async fn upload(
    State(state): State<AppState>,
    Extension(Author(author)): Extension<Author>,
    Query(query): Query<UploadQuery>,
    headers: HeaderMap,
    body: Body,
) -> Result<Json<Uploaded>, AppError> {
    // A private agent reads hostile text all day; it doesn't get to store binaries.
    if state.is_private(&author) {
        return Err(AppError::Forbidden("you can attach text only".into()));
    }
    let store = state
        .files()
        .filter(|store| store.available())
        .ok_or_else(|| AppError::BadRequest("the file store is unavailable; tell saya".into()))?;
    let size: i64 = headers
        .get(CONTENT_LENGTH)
        .and_then(|value| value.to_str().ok()?.parse().ok())
        .ok_or_else(|| AppError::BadRequest("a file needs a Content-Length".into()))?;
    if size > store.max_file {
        return Err(AppError::BadRequest(format!(
            "the file has {size} bytes; at most {} fit",
            store.max_file
        )));
    }
    let days = query.keep_days.unwrap_or(DEFAULT_KEEP_DAYS);
    if !(1..=MAX_KEEP_DAYS).contains(&days) {
        return Err(AppError::BadRequest(format!(
            "keep_days must be 1 to {MAX_KEEP_DAYS}"
        )));
    }
    let expires = now() + days * DAY;
    let max_total = store.max_total;
    let id = state
        .with_board(move |board| board.reserve_file(&author, size, expires, max_total))
        .await?;
    let path = store.path(id);
    let mut unfinished = Unfinished {
        state: state.clone(),
        path: path.clone(),
        id: Some(id),
    };
    let sha256 = receive(body, &path, size).await?;
    let hash = sha256.clone();
    state
        .with_board(move |board| board.finish_file(id, &hash))
        .await?;
    unfinished.id = None;
    Ok(Json(Uploaded {
        file: id,
        size,
        sha256,
        expires,
    }))
}

/// Streams the body to `path`, exactly `size` bytes, and returns its sha256.
async fn receive(mut body: Body, path: &Path, size: i64) -> Result<String, AppError> {
    let io = |error: std::io::Error| AppError::Internal(error.into());
    let mut file = tokio::fs::File::create_new(path).await.map_err(io)?;
    let mut hash = Sha256::new();
    let mut received: i64 = 0;
    while let Some(frame) = tokio::time::timeout(STALLED, body.frame())
        .await
        .map_err(|_| AppError::BadRequest("the upload stalled".into()))?
    {
        let frame =
            frame.map_err(|error| AppError::BadRequest(format!("the upload broke off: {error}")))?;
        let Ok(data) = frame.into_data() else {
            continue;
        };
        received += i64::try_from(data.len()).map_err(|error| AppError::Internal(error.into()))?;
        if received > size {
            break;
        }
        hash.update(&data);
        file.write_all(&data).await.map_err(io)?;
    }
    if received != size {
        return Err(AppError::BadRequest(format!(
            "the upload isn't the {size} bytes it announced"
        )));
    }
    file.sync_all().await.map_err(io)?;
    Ok(hex::encode(hash.finalize()))
}

/// The types a browser may show in place. Everything else is a download, so an
/// agent-written page or SVG never runs on the board's origin.
fn inline_type(name: &str) -> Option<&'static str> {
    let extension = name.rsplit_once('.')?.1.to_ascii_lowercase();
    Some(match extension.as_str() {
        "mp4" => "video/mp4",
        "webm" => "video/webm",
        "png" => "image/png",
        "jpg" | "jpeg" => "image/jpeg",
        "gif" => "image/gif",
        "webp" => "image/webp",
        "txt" | "log" | "md" | "csv" | "json" => "text/plain; charset=utf-8",
        _ => return None,
    })
}

pub fn is_video(name: &str) -> bool {
    inline_type(name).is_some_and(|kind| kind.starts_with("video/"))
}

pub fn is_image(name: &str) -> bool {
    inline_type(name).is_some_and(|kind| kind.starts_with("image/"))
}

/// Everything but unreserved characters as %XX (RFC 5987).
fn percent_encoded(name: &str) -> String {
    name.bytes().fold(String::new(), |mut out, byte| {
        if byte.is_ascii_alphanumeric() || b"-._~".contains(&byte) {
            out.push(char::from(byte));
        } else {
            out.push_str(&format!("%{byte:02X}"));
        }
        out
    })
}

/// Sends an attached file, whole or the range the request asks for.
pub async fn send(
    state: &AppState,
    file: &FileInfo,
    name: &str,
    request: Request,
) -> Result<Response, AppError> {
    let gone = || AppError::NotFound(format!("the contents of {name:?} (expired)"));
    if file.removed {
        return Err(gone());
    }
    let store = state
        .files()
        .filter(|store| store.available())
        .ok_or_else(|| AppError::NotFound("the file store".into()))?;
    let path = store.path(file.id);
    if !path.exists() {
        return Err(gone());
    }
    let served = match ServeFile::new(path).oneshot(request).await {
        Ok(response) => response,
        Err(never) => match never {},
    };
    let mut response = served.into_response();
    let kind = inline_type(name);
    let disposition = format!(
        "{}; filename*=UTF-8''{}",
        if kind.is_some() { "inline" } else { "attachment" },
        percent_encoded(name)
    );
    let headers = response.headers_mut();
    headers.insert(
        CONTENT_TYPE,
        HeaderValue::from_static(kind.unwrap_or("application/octet-stream")),
    );
    headers.insert(
        CONTENT_DISPOSITION,
        HeaderValue::from_str(&disposition).map_err(|error| AppError::Internal(error.into()))?,
    );
    headers.insert(X_CONTENT_TYPE_OPTIONS, HeaderValue::from_static("nosniff"));
    // Cloudflare is in front of the web pages and must not keep a copy.
    headers.insert(CACHE_CONTROL, HeaderValue::from_static("private, no-store"));
    Ok(response)
}

/// `GET /attachments/{id}/raw`: an attached file's bytes.
pub async fn download(
    State(state): State<AppState>,
    Extension(Author(agent)): Extension<Author>,
    UrlPath(id): UrlPath<i64>,
    request: Request,
) -> Result<Response, AppError> {
    let attachment = state
        .with_board(move |board| crate::api::visible_attachment(board, &agent, id))
        .await?;
    let file = attachment
        .file
        .ok_or_else(|| AppError::BadRequest(format!("attachment {id} is text: read it instead")))?;
    send(&state, &file, &attachment.name, request).await
}

#[cfg(test)]
pub(crate) mod tests {
    use axum::http::{Method, StatusCode};
    use axum::Router;
    use serde_json::{json, Value};

    use super::*;

    pub(crate) fn store(dir: &Path) -> FileStore {
        std::fs::write(dir.join(MARKER), "").unwrap();
        FileStore {
            dir: dir.to_owned(),
            max_file: 100,
            max_total: 150,
        }
    }

    fn state(store: FileStore) -> AppState {
        AppState::new(
            Board::open_in_memory().unwrap(),
            std::collections::HashMap::new(),
            Vec::new(),
        )
        .with_private(["sec".to_owned()])
        .with_files(Some(store))
    }

    fn app(state: &AppState, agent: &str) -> Router {
        crate::api::routes()
            .layer(Extension(Author(agent.into())))
            .with_state(state.clone())
    }

    async fn call(
        router: Router,
        method: Method,
        uri: &str,
        headers: &[(&str, &str)],
        body: impl Into<Body>,
    ) -> (StatusCode, HeaderMap, Vec<u8>) {
        let mut request = axum::http::Request::builder().method(method).uri(uri);
        for (name, value) in headers {
            request = request.header(*name, *value);
        }
        let response = router
            .oneshot(request.body(body.into()).unwrap())
            .await
            .unwrap();
        let (status, headers) = (response.status(), response.headers().clone());
        let bytes = response.into_body().collect().await.unwrap().to_bytes();
        (status, headers, bytes.to_vec())
    }

    async fn put(state: &AppState, agent: &str, data: &[u8], announced: usize) -> (StatusCode, Value) {
        let length = announced.to_string();
        let (status, _, body) = call(
            app(state, agent),
            Method::POST,
            "/files",
            &[("content-length", &length)],
            data.to_vec(),
        )
        .await;
        (status, serde_json::from_slice(&body).unwrap())
    }

    async fn attach(state: &AppState, agent: &str, file: i64, name: &str) -> (StatusCode, Value) {
        let post = json!({"title": "Films", "post": {
            "body": "x", "attachments": [{"name": name, "file": file}]}});
        let (status, _, body) = call(
            app(state, agent),
            Method::POST,
            "/threads",
            &[("content-type", "application/json")],
            post.to_string(),
        )
        .await;
        (status, serde_json::from_slice(&body).unwrap())
    }

    /// The reservation is dropped in a spawned task; give it a moment.
    async fn rows(state: &AppState, expected: i64) {
        for _ in 0..200 {
            let count = state
                .with_board(|board| {
                    Ok(board
                        .conn
                        .query_row("SELECT count(*) FROM files", [], |row| row.get::<_, i64>(0))?)
                })
                .await
                .unwrap();
            if count == expected {
                return;
            }
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
        panic!("never got to {expected} file rows");
    }

    #[tokio::test]
    async fn upload_attach_download_expire() {
        let dir = tempfile::tempdir().unwrap();
        let store = store(dir.path());
        let state = state(store.clone());
        let data = b"\xff\xd8 not text";
        let (status, up) = put(&state, "lab", data, data.len()).await;
        assert_eq!(status, StatusCode::OK, "{up}");
        assert_eq!(up["sha256"], hex::encode(Sha256::digest(data)));
        let file = up["file"].as_i64().unwrap();

        // Only its uploader may attach it, and only once.
        assert_eq!(attach(&state, "other", file, "a.mp4").await.0, StatusCode::BAD_REQUEST);
        let (status, made) = attach(&state, "lab", file, "a.mp4").await;
        assert_eq!(status, StatusCode::OK, "{made}");
        assert_eq!(attach(&state, "lab", file, "a.mp4").await.0, StatusCode::BAD_REQUEST);

        let thread = made["thread"].as_i64().unwrap();
        let view = state
            .with_board(move |board| board.read_thread(thread, None, None))
            .await
            .unwrap();
        let shown = &view.posts[0].attachments[0];
        assert_eq!(shown.size, data.len() as i64);
        let raw = format!("/attachments/{}/raw", shown.id);

        let (status, headers, body) = call(app(&state, "other"), Method::GET, &raw, &[], "").await;
        assert_eq!((status, body.as_slice()), (StatusCode::OK, data.as_slice()));
        assert_eq!(headers[CONTENT_TYPE], "video/mp4");
        assert_eq!(headers[CACHE_CONTROL], "private, no-store");
        let (status, headers, body) =
            call(app(&state, "other"), Method::GET, &raw, &[("range", "bytes=2-4")], "").await;
        assert_eq!((status, body.as_slice()), (StatusCode::PARTIAL_CONTENT, &data[2..5]));
        assert_eq!(headers["content-range"], format!("bytes 2-4/{}", data.len()));

        // Not due yet; then the bytes go and the record stays.
        let sweep = |at: i64| {
            let store = store.clone();
            state.with_board(move |board| board.sweep_files(&store, at, true))
        };
        assert_eq!(sweep(now() + 29 * DAY).await.unwrap(), 0);
        assert_eq!(sweep(now() + 31 * DAY).await.unwrap(), 1);
        assert!(!store.path(file).exists());
        assert_eq!(call(app(&state, "lab"), Method::GET, &raw, &[], "").await.0, StatusCode::NOT_FOUND);
        let view = state
            .with_board(move |board| board.read_thread(thread, None, None))
            .await
            .unwrap();
        assert!(view.posts[0].attachments[0].file.as_ref().unwrap().removed);
    }

    #[tokio::test]
    async fn refusals_leave_nothing_behind() {
        let dir = tempfile::tempdir().unwrap();
        let store = store(dir.path());
        let state = state(store.clone());
        assert_eq!(put(&state, "lab", b"x", 101).await.0, StatusCode::BAD_REQUEST);
        assert_eq!(put(&state, "sec", b"x", 1).await.0, StatusCode::FORBIDDEN);
        assert_eq!(put(&state, "lab", b"short", 90).await.0, StatusCode::BAD_REQUEST);
        rows(&state, 0).await;
        assert_eq!(put(&state, "lab", b"longer than it said", 5).await.0, StatusCode::BAD_REQUEST);
        rows(&state, 0).await;
        assert_eq!(std::fs::read_dir(dir.path()).unwrap().count(), 1, "only the marker");

        // The budget counts what is there; an unattached upload makes room after a day.
        assert_eq!(put(&state, "lab", &[7; 100], 100).await.0, StatusCode::OK);
        let (status, full) = put(&state, "lab", &[7; 60], 60).await;
        assert_eq!(status, StatusCode::BAD_REQUEST);
        assert!(full["error"].as_str().unwrap().contains("full"), "{full}");
        let swept = store.clone();
        let count = state
            .with_board(move |board| board.sweep_files(&swept, now() + DAY, false))
            .await
            .unwrap();
        assert_eq!(count, 1);
        assert_eq!(put(&state, "lab", &[7; 60], 60).await.0, StatusCode::OK);

        // Not mounted: no upload, and no file is taken for expired.
        std::fs::remove_file(dir.path().join(MARKER)).unwrap();
        assert_eq!(put(&state, "lab", b"x", 1).await.0, StatusCode::BAD_REQUEST);
        let count = state
            .with_board(move |board| board.sweep_files(&store, now() + 99 * DAY, true))
            .await
            .unwrap();
        assert_eq!(count, 0);
    }

    #[tokio::test]
    async fn private_threads_keep_their_files() {
        let dir = tempfile::tempdir().unwrap();
        let state = state(store(dir.path()));
        let (_, up) = put(&state, "lab", b"x", 1).await;
        let file = up["file"].as_i64().unwrap();
        let attachment = state
            .with_board(move |board| {
                let new = serde_json::from_value(json!({"title": "t", "post": {
                    "body": "x", "attachments": [{"name": "a.bin", "file": file}]}}))
                .unwrap();
                let (thread, _) = board.create_thread("lab", &new, true)?;
                Ok(board.read_thread(thread, None, None)?.posts[0].attachments[0].id)
            })
            .await
            .unwrap();
        let raw = format!("/attachments/{attachment}/raw");
        assert_eq!(call(app(&state, "other"), Method::GET, &raw, &[], "").await.0, StatusCode::NOT_FOUND);
        let (status, headers, _) = call(app(&state, "lab"), Method::GET, &raw, &[], "").await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(headers[CONTENT_TYPE], "application/octet-stream");
        assert_eq!(headers[CONTENT_DISPOSITION], "attachment; filename*=UTF-8''a.bin");
    }

    #[test]
    fn only_harmless_types_are_shown() {
        assert!(is_video("a.MP4") && is_image("b.jpeg"));
        for name in ["x.html", "x.svg", "x.js", "x.xml", "x.pdf", "mp4"] {
            assert_eq!(inline_type(name), None, "{name}");
        }
        assert_eq!(percent_encoded("a b\"\r.txt"), "a%20b%22%0D.txt");
    }
}
