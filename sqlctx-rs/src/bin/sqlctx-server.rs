//! Rust-native HTTP runtime server for sqlctx.
//!
//! This server exposes semantic compile/execute operations over HTTP using axum.

use std::collections::HashMap;
use std::env;
use std::fmt;
#[cfg(feature = "runtime-server-adbc")]
use std::io;
use std::path::PathBuf;
use std::sync::Arc;
#[cfg(feature = "runtime-server-adbc")]
use std::time::Duration;

#[cfg(feature = "runtime-server-adbc")]
use adbc_core::options::{OptionConnection, OptionDatabase, OptionValue};
#[cfg(feature = "runtime-server-adbc")]
use axum::body::Bytes;
use axum::body::{to_bytes, Body};
use axum::extract::{Path, Query, Request, State};
use axum::http::{header, HeaderMap, HeaderValue, Method, StatusCode};
use axum::middleware::{self, Next};
use axum::response::{IntoResponse, Response};
use axum::routing::{get, post};
use axum::{Json, Router};
use polyglot_sql::expressions::Select;
use polyglot_sql::{traversal::ExpressionWalk, Dialect, DialectType, Expression, TokenType};
use rust_embed::RustEmbed;
use serde::{Deserialize, Serialize};
use serde_json::{json, Map as JsonMap, Value as JsonValue};
use sqlctx::core::AccessRule;
#[cfg(feature = "runtime-server-adbc")]
use sqlctx::db::{AdbcCancellation, ConnectionSpec};
use sqlctx::runtime::interpolate_query_filters;
#[cfg(feature = "runtime-server-adbc")]
use sqlctx::{AdbcExecutionRequest, AdbcValue};
use sqlctx::{Metric, Model, Relationship, RelationshipType, SemanticQuery, SqlctxRuntime};
#[cfg(feature = "runtime-server-adbc")]
use tokio::sync::Semaphore;
#[cfg(feature = "runtime-server-adbc")]
use tokio::time::{sleep_until, timeout_at, Instant};

/// The built web UI bundle, baked into the binary (synced from webapp/ by scripts/build_webapp.py).
#[derive(RustEmbed)]
#[folder = "ui/"]
struct WebUi;

fn is_missing_asset_path(path: &str) -> bool {
    if path.starts_with("assets/") {
        return true;
    }
    let last_segment = path.rsplit('/').next().unwrap_or("");
    last_segment.contains('.')
}

/// Serve a UI asset by path, falling back to index.html for client-side routes.
/// Missing static asset paths (e.g. `/assets/*` or files with extensions) return 404.
fn serve_ui_asset(path: &str) -> Response {
    let path = if path.is_empty() { "index.html" } else { path };
    if let Some(file) = WebUi::get(path) {
        let mime = mime_guess::from_path(path).first_or_octet_stream();
        return (
            [(header::CONTENT_TYPE, mime.as_ref().to_string())],
            file.data.into_owned(),
        )
            .into_response();
    }
    if is_missing_asset_path(path) {
        return StatusCode::NOT_FOUND.into_response();
    }
    match WebUi::get("index.html") {
        Some(index) => (
            [(header::CONTENT_TYPE, "text/html".to_string())],
            index.data.into_owned(),
        )
            .into_response(),
        None => StatusCode::NOT_FOUND.into_response(),
    }
}

/// Router fallback: serves the embedded UI for GET/HEAD client-side routes not matched by an API
/// route. Non-GET/HEAD methods return 405 Method Not Allowed and missing static assets return 404.
async fn ui_fallback(request: Request) -> Response {
    if !matches!(request.method(), &Method::GET | &Method::HEAD) {
        return StatusCode::METHOD_NOT_ALLOWED.into_response();
    }
    serve_ui_asset(request.uri().path().trim_start_matches('/'))
}

#[cfg(feature = "runtime-server-adbc")]
type DatabaseOption = (OptionDatabase, OptionValue);
#[cfg(not(feature = "runtime-server-adbc"))]
type DatabaseOption = (String, String);
#[cfg(feature = "runtime-server-adbc")]
type ConnectionOption = (OptionConnection, OptionValue);
#[cfg(not(feature = "runtime-server-adbc"))]
type ConnectionOption = (String, String);

const ARROW_STREAM_MEDIA_TYPE: &str = "application/vnd.apache.arrow.stream";
const USER_ATTRS_HEADER: &str = "x-sqlctx-user";
const DEFAULT_MAX_CONCURRENT_QUERIES: usize = 16;
const DEFAULT_QUERY_TIMEOUT_SECS: u64 = 30;
const DEFAULT_MAX_RESULT_ROWS: usize = 100_000;
const DEFAULT_MAX_RESULT_BYTES: usize = 64 * 1024 * 1024;
#[cfg(feature = "runtime-server-adbc")]
const ARROW_STREAM_CAPACITY: usize = 8;

fn redact_uri_for_log(uri: &str) -> String {
    #[cfg(feature = "runtime-server-adbc")]
    {
        ConnectionSpec::redact_url(uri)
    }
    #[cfg(not(feature = "runtime-server-adbc"))]
    {
        if let Some(scheme_idx) = uri.find("://") {
            let after_scheme = &uri[scheme_idx + 3..];
            if let Some(at_idx) = after_scheme.find('@') {
                let prefix = &uri[..scheme_idx + 3];
                let rest = &after_scheme[at_idx + 1..];
                let host_only = rest.split('?').next().unwrap_or(rest);
                return format!("{prefix}<redacted>@{host_only}");
            }
            if let Some(q_idx) = uri.find('?') {
                return format!("{}?<redacted>", &uri[..q_idx]);
            }
        }
        uri.to_string()
    }
}

#[cfg_attr(not(feature = "runtime-server-adbc"), allow(dead_code))]
#[derive(Clone)]
struct AppState {
    runtime: Arc<SqlctxRuntime>,
    enforce_visibility: bool,
    trust_user_header: bool,
    default_user_attributes: Option<JsonMap<String, JsonValue>>,
    adbc_driver: Option<String>,
    adbc_uri: Option<String>,
    adbc_entrypoint: Option<String>,
    database_options: Vec<DatabaseOption>,
    connection_options: Vec<ConnectionOption>,
    #[cfg(feature = "runtime-server-adbc")]
    adbc_semaphore: Arc<Semaphore>,
    max_concurrent_queries: usize,
    query_timeout_secs: u64,
    max_result_rows: usize,
    max_result_bytes: usize,
}

impl fmt::Debug for AppState {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("AppState")
            .field("enforce_visibility", &self.enforce_visibility)
            .field("trust_user_header", &self.trust_user_header)
            .field(
                "default_user_attributes",
                &self.default_user_attributes.as_ref().map(|_| "<redacted>"),
            )
            .field("adbc_driver", &self.adbc_driver)
            .field(
                "adbc_uri",
                &self.adbc_uri.as_deref().map(redact_uri_for_log),
            )
            .field("adbc_entrypoint", &self.adbc_entrypoint)
            .field("database_options_count", &self.database_options.len())
            .field("connection_options_count", &self.connection_options.len())
            .field("max_concurrent_queries", &self.max_concurrent_queries)
            .field("query_timeout_secs", &self.query_timeout_secs)
            .field("max_result_rows", &self.max_result_rows)
            .field("max_result_bytes", &self.max_result_bytes)
            .finish()
    }
}

#[derive(Clone)]
struct HttpControls {
    auth_token: Option<String>,
    cors_origins: Vec<String>,
    max_request_body_bytes: usize,
    trust_user_header: bool,
}

impl fmt::Debug for HttpControls {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("HttpControls")
            .field(
                "auth_token",
                &self.auth_token.as_ref().map(|_| "<redacted>"),
            )
            .field("cors_origins", &self.cors_origins)
            .field("max_request_body_bytes", &self.max_request_body_bytes)
            .field("trust_user_header", &self.trust_user_header)
            .finish()
    }
}

#[derive(Default)]
struct ServerConfig {
    models_path: String,
    bind: String,
    auth_token: Option<String>,
    cors_origins: Vec<String>,
    max_request_body_bytes: usize,
    enforce_visibility: bool,
    trust_user_header: bool,
    user_attributes: Option<JsonMap<String, JsonValue>>,
    adbc_driver: Option<String>,
    adbc_uri: Option<String>,
    adbc_entrypoint: Option<String>,
    database_options: Vec<DatabaseOption>,
    connection_options: Vec<ConnectionOption>,
    max_concurrent_queries: usize,
    query_timeout_secs: u64,
    max_result_rows: usize,
    max_result_bytes: usize,
}

impl fmt::Debug for ServerConfig {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("ServerConfig")
            .field("models_path", &self.models_path)
            .field("bind", &self.bind)
            .field(
                "auth_token",
                &self.auth_token.as_ref().map(|_| "<redacted>"),
            )
            .field("cors_origins", &self.cors_origins)
            .field("max_request_body_bytes", &self.max_request_body_bytes)
            .field("enforce_visibility", &self.enforce_visibility)
            .field("trust_user_header", &self.trust_user_header)
            .field(
                "user_attributes",
                &self.user_attributes.as_ref().map(|_| "<redacted>"),
            )
            .field("adbc_driver", &self.adbc_driver)
            .field(
                "adbc_uri",
                &self.adbc_uri.as_deref().map(redact_uri_for_log),
            )
            .field("adbc_entrypoint", &self.adbc_entrypoint)
            .field("database_options_count", &self.database_options.len())
            .field("connection_options_count", &self.connection_options.len())
            .field("max_concurrent_queries", &self.max_concurrent_queries)
            .field("query_timeout_secs", &self.query_timeout_secs)
            .field("max_result_rows", &self.max_result_rows)
            .field("max_result_bytes", &self.max_result_bytes)
            .finish()
    }
}

#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
struct QueryRequest {
    #[serde(default)]
    dimensions: Vec<String>,
    #[serde(default)]
    metrics: Vec<String>,
    #[serde(default, rename = "where")]
    where_clause: Option<String>,
    #[serde(default)]
    filters: Vec<String>,
    #[serde(default)]
    segments: Vec<String>,
    #[serde(default)]
    order_by: Vec<String>,
    #[serde(default)]
    limit: Option<usize>,
    #[serde(default)]
    offset: Option<usize>,
    #[serde(default)]
    ungrouped: bool,
    #[serde(default)]
    use_preaggregations: bool,
    #[serde(default)]
    timezone: Option<String>,
    #[serde(default)]
    parameters: JsonMap<String, JsonValue>,
}

#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
struct SQLRequest {
    query: String,
}

#[derive(Debug, Clone, Default, Deserialize)]
#[serde(deny_unknown_fields)]
struct ResponseFormatParams {
    format: Option<String>,
    transport: Option<String>,
    stream: Option<String>,
}

#[derive(Debug, Clone, Copy, Eq, PartialEq)]
enum ArrowTransport {
    Buffered,
    Chunked,
}

#[derive(Debug, Clone, Copy, Eq, PartialEq)]
enum ResponseFormat {
    Json,
    Arrow(ArrowTransport),
}

#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
struct GetModelsRequest {
    #[serde(default)]
    model_names: Vec<String>,
}

#[derive(Debug, Serialize)]
struct ErrorResponse {
    error: String,
}

fn json_error(status: StatusCode, message: impl Into<String>) -> (StatusCode, Json<ErrorResponse>) {
    (
        status,
        Json(ErrorResponse {
            error: message.into(),
        }),
    )
}

fn json_error_response(status: StatusCode, message: impl Into<String>) -> Response {
    (
        status,
        Json(ErrorResponse {
            error: message.into(),
        }),
    )
        .into_response()
}

fn resolve_response_format(
    params: &ResponseFormatParams,
    headers: &HeaderMap,
) -> Result<ResponseFormat, (StatusCode, Json<ErrorResponse>)> {
    let response_format = if let Some(format) = params.format.as_deref() {
        match format.to_ascii_lowercase().as_str() {
            "json" => ResponseFormat::Json,
            "arrow" => ResponseFormat::Arrow(resolve_arrow_transport(params)?),
            other => {
                return Err(json_error(
                    StatusCode::BAD_REQUEST,
                    format!("unsupported response format '{other}'"),
                ));
            }
        }
    } else {
        let wants_arrow = headers
            .get(header::ACCEPT)
            .and_then(|value| value.to_str().ok())
            .map(|value| value.contains(ARROW_STREAM_MEDIA_TYPE))
            .unwrap_or(false);
        if wants_arrow {
            ResponseFormat::Arrow(resolve_arrow_transport(params)?)
        } else {
            ResponseFormat::Json
        }
    };

    if response_format == ResponseFormat::Json
        && (params.transport.is_some() || params.stream.is_some())
    {
        return Err(json_error(
            StatusCode::BAD_REQUEST,
            "chunked transport streaming is only supported for Arrow responses",
        ));
    }

    Ok(response_format)
}

fn resolve_arrow_transport(
    params: &ResponseFormatParams,
) -> Result<ArrowTransport, (StatusCode, Json<ErrorResponse>)> {
    let mut transport = ArrowTransport::Buffered;

    if let Some(value) = params.transport.as_deref() {
        transport = match value.to_ascii_lowercase().as_str() {
            "buffered" | "buffer" => ArrowTransport::Buffered,
            "chunked" | "stream" | "streaming" => ArrowTransport::Chunked,
            other => {
                return Err(json_error(
                    StatusCode::BAD_REQUEST,
                    format!("unsupported Arrow transport '{other}'"),
                ));
            }
        };
    }

    if let Some(value) = params.stream.as_deref() {
        let stream_transport = match value.to_ascii_lowercase().as_str() {
            "true" | "1" | "yes" | "chunked" | "stream" | "streaming" => ArrowTransport::Chunked,
            "false" | "0" | "no" | "buffered" | "buffer" => ArrowTransport::Buffered,
            other => {
                return Err(json_error(
                    StatusCode::BAD_REQUEST,
                    format!("unsupported Arrow stream option '{other}'"),
                ));
            }
        };
        if params.transport.is_some() && transport != stream_transport {
            return Err(json_error(
                StatusCode::BAD_REQUEST,
                "conflicting Arrow transport and stream options",
            ));
        }
        transport = stream_transport;
    }

    Ok(transport)
}

#[cfg(feature = "runtime-server-adbc")]
fn arrow_response(bytes: Vec<u8>, row_count: usize) -> Response {
    let mut response = Body::from(bytes).into_response();
    let headers = response.headers_mut();
    headers.insert(
        header::CONTENT_TYPE,
        HeaderValue::from_static(ARROW_STREAM_MEDIA_TYPE),
    );
    headers.insert(
        "x-sqlctx-row-count",
        HeaderValue::from_str(&row_count.to_string()).expect("row count header should be valid"),
    );
    headers.insert("x-sqlctx-dialect", HeaderValue::from_static("generic"));
    headers.insert(
        "x-sqlctx-arrow-transport",
        HeaderValue::from_static("buffered"),
    );
    response
}

#[cfg(feature = "runtime-server-adbc")]
struct ArrowBody {
    receiver: tokio::sync::mpsc::Receiver<Bytes>,
    completion: Option<tokio::task::JoinHandle<io::Result<()>>>,
    deadline: std::pin::Pin<Box<tokio::time::Sleep>>,
}

#[cfg(feature = "runtime-server-adbc")]
impl tokio_stream::Stream for ArrowBody {
    type Item = io::Result<Bytes>;

    fn poll_next(
        self: std::pin::Pin<&mut Self>,
        cx: &mut std::task::Context<'_>,
    ) -> std::task::Poll<Option<Self::Item>> {
        use std::future::Future;
        use std::task::{ready, Poll};
        let body = self.get_mut();
        let Some(completion) = &mut body.completion else {
            return Poll::Ready(None);
        };
        if Instant::now() >= body.deadline.deadline() || body.deadline.as_mut().poll(cx).is_ready()
        {
            body.receiver.close();
            body.completion = None;
            return Poll::Ready(Some(Err(io::Error::new(
                io::ErrorKind::TimedOut,
                "Arrow stream timed out",
            ))));
        }
        if let Some(chunk) = ready!(body.receiver.poll_recv(cx)) {
            return Poll::Ready(Some(Ok(chunk)));
        }
        // Channel closure alone cannot distinguish a successful EOF from a panic.
        let result = ready!(std::pin::Pin::new(completion).poll(cx));
        body.completion = None;
        Poll::Ready(match result {
            Ok(Ok(())) => None,
            Ok(Err(error)) => Some(Err(error)),
            Err(_) => Some(Err(io::Error::other(
                "Arrow producer terminated unexpectedly",
            ))),
        })
    }
}

#[cfg(feature = "runtime-server-adbc")]
async fn arrow_chunked_response(
    state: &AppState,
    timeout: Duration,
    produce: impl FnOnce(
            &mut dyn FnMut(),
            &mut dyn FnMut(Vec<u8>) -> Result<(), ()>,
            &AdbcCancellation,
        ) -> sqlctx::Result<usize>
        + Send
        + 'static,
) -> Result<Response, (StatusCode, Json<ErrorResponse>)> {
    let deadline = Instant::now()
        .checked_add(timeout)
        .ok_or_else(|| json_error(StatusCode::INTERNAL_SERVER_ERROR, "Invalid query timeout"))?;
    let (sender, receiver) = tokio::sync::mpsc::channel(ARROW_STREAM_CAPACITY);
    let (ready_tx, ready_rx) = tokio::sync::oneshot::channel();
    let cancellation = AdbcCancellation::default();
    let driver_cancel = cancellation.clone();
    let output = sender.clone();
    let producer = tokio::task::spawn_blocking(move || {
        if output.is_closed() || Instant::now() >= deadline {
            return Ok(());
        }
        let mut ready_tx = Some(ready_tx);
        let result = produce(
            &mut || {
                if let Some(tx) = ready_tx.take() {
                    let _ = tx.send(Ok(()));
                }
            },
            &mut |chunk| {
                // The body may be completely unpolled when the client is slow.
                if Instant::now() >= deadline {
                    return Err(());
                }
                tokio::runtime::Handle::current()
                    .block_on(timeout_at(deadline, output.send(Bytes::from(chunk))))
                    .map_err(|_| ())?
                    .map_err(|_| ())
            },
            &driver_cancel,
        );
        if let Some(tx) = ready_tx {
            let _ = tx.send(result.map(|_| ()));
            return Ok(());
        }
        result
            .map(|_| ())
            .map_err(|_| io::Error::other("Arrow stream execution failed"))
    });

    // Watch independently of body polling, including native calls between batches.
    // The blocking worker holds the permit until the driver actually stops.
    let completion = tokio::spawn(async move {
        tokio::select! {
            biased;
            outcome = producer => return outcome.unwrap_or_else(|_| {
                Err(io::Error::other("Arrow producer terminated unexpectedly"))
            }),
            _ = sender.closed() => (),
            _ = sleep_until(deadline) => (),
        }
        tokio::task::spawn_blocking(move || cancellation.cancel());
        Ok(())
    });
    let ready = timeout_at(deadline, ready_rx).await;
    if Instant::now() >= deadline {
        return Err(json_error(
            StatusCode::GATEWAY_TIMEOUT,
            "Query execution timed out",
        ));
    }
    ready
        .map_err(|_| json_error(StatusCode::GATEWAY_TIMEOUT, "Query execution timed out"))?
        .map_err(|_| {
            json_error(
                StatusCode::INTERNAL_SERVER_ERROR,
                "Query execution terminated unexpectedly",
            )
        })?
        .map_err(|e| sanitize_adbc_error(&e, state))?;

    let mut response = Body::from_stream(ArrowBody {
        receiver,
        completion: Some(completion),
        deadline: Box::pin(sleep_until(deadline)),
    })
    .into_response();
    let headers = response.headers_mut();
    headers.insert(
        header::CONTENT_TYPE,
        HeaderValue::from_static(ARROW_STREAM_MEDIA_TYPE),
    );
    headers.insert("x-sqlctx-dialect", HeaderValue::from_static("generic"));
    headers.insert(
        "x-sqlctx-arrow-transport",
        HeaderValue::from_static("chunked"),
    );
    Ok(response)
}

fn constant_time_eq(a: &[u8], b: &[u8]) -> bool {
    let max_len = a.len().max(b.len());
    let mut diff = (a.len() ^ b.len()) as u64;
    for i in 0..max_len {
        let ab = if i < a.len() { a[i] } else { 0 };
        let bb = if i < b.len() { b[i] } else { 0 };
        diff |= (ab ^ bb) as u64;
    }
    diff == 0
}

fn bearer_token_matches(header_value: &str, expected: &str) -> bool {
    let Some((scheme, token)) = header_value.split_once(' ') else {
        return false;
    };
    scheme.eq_ignore_ascii_case("bearer") && constant_time_eq(token.as_bytes(), expected.as_bytes())
}

#[derive(Clone)]
struct CorsMatch {
    origin: HeaderValue,
    vary_origin: bool,
    allow_user_header: bool,
}

fn cors_allowed_origin(controls: &HttpControls, request: &Request) -> Option<CorsMatch> {
    if controls.cors_origins.is_empty() {
        return None;
    }
    let origin = request.headers().get(header::ORIGIN)?.to_str().ok()?;
    if controls.cors_origins.iter().any(|allowed| allowed == "*") {
        return Some(CorsMatch {
            origin: HeaderValue::from_static("*"),
            vary_origin: false,
            allow_user_header: controls.trust_user_header,
        });
    }
    controls
        .cors_origins
        .iter()
        .any(|allowed| allowed == origin)
        .then(|| {
            HeaderValue::from_str(origin).ok().map(|origin| CorsMatch {
                origin,
                vary_origin: true,
                allow_user_header: controls.trust_user_header,
            })
        })
        .flatten()
}

fn apply_cors(mut response: Response, cors: Option<CorsMatch>) -> Response {
    if let Some(cors) = cors {
        let headers = response.headers_mut();
        headers.insert(header::ACCESS_CONTROL_ALLOW_ORIGIN, cors.origin);
        if cors.vary_origin {
            headers.append(header::VARY, HeaderValue::from_static("Origin"));
        }
        headers.insert(
            header::ACCESS_CONTROL_ALLOW_METHODS,
            HeaderValue::from_static("GET,POST,OPTIONS"),
        );
        headers.insert(
            header::ACCESS_CONTROL_ALLOW_HEADERS,
            HeaderValue::from_static(if cors.allow_user_header {
                "authorization,content-type,x-sqlctx-user"
            } else {
                "authorization,content-type"
            }),
        );
        headers.insert(
            header::ACCESS_CONTROL_MAX_AGE,
            HeaderValue::from_static("600"),
        );
    }
    response
}

fn is_length_limit_error(err: &axum::Error) -> bool {
    let mut source: Option<&(dyn std::error::Error + 'static)> = Some(err);
    while let Some(current) = source {
        if current
            .to_string()
            .to_ascii_lowercase()
            .contains("length limit")
        {
            return true;
        }
        source = current.source();
    }
    false
}

async fn http_controls_middleware(
    State(controls): State<Arc<HttpControls>>,
    mut request: Request,
    next: Next,
) -> Response {
    let cors = cors_allowed_origin(&controls, &request);
    if request.method() == Method::OPTIONS {
        return apply_cors(StatusCode::NO_CONTENT.into_response(), cors);
    }

    if request.uri().path() != "/readyz" {
        if let Some(expected) = &controls.auth_token {
            let authorized = request
                .headers()
                .get(header::AUTHORIZATION)
                .and_then(|value| value.to_str().ok())
                .is_some_and(|value| bearer_token_matches(value, expected));
            if !authorized {
                let mut response = json_error_response(StatusCode::UNAUTHORIZED, "Unauthorized");
                response
                    .headers_mut()
                    .insert(header::WWW_AUTHENTICATE, HeaderValue::from_static("Bearer"));
                return apply_cors(response, cors);
            }
        }
    }

    if matches!(
        request.method(),
        &Method::POST | &Method::PUT | &Method::PATCH | &Method::DELETE
    ) {
        if let Some(raw_len) = request.headers().get(header::CONTENT_LENGTH) {
            match raw_len
                .to_str()
                .ok()
                .and_then(|value| value.trim().parse::<usize>().ok())
            {
                Some(content_length) if content_length > controls.max_request_body_bytes => {
                    return apply_cors(
                        json_error_response(
                            StatusCode::PAYLOAD_TOO_LARGE,
                            format!(
                                "Request body exceeds {} bytes",
                                controls.max_request_body_bytes
                            ),
                        ),
                        cors,
                    );
                }
                None => {
                    return apply_cors(
                        json_error_response(
                            StatusCode::BAD_REQUEST,
                            "Invalid Content-Length header",
                        ),
                        cors,
                    );
                }
                _ => {}
            }
        }

        let (parts, body) = request.into_parts();
        let read_limit = controls.max_request_body_bytes.saturating_add(1);
        let bytes = match to_bytes(body, read_limit).await {
            Ok(bytes) if bytes.len() <= controls.max_request_body_bytes => bytes,
            Ok(_) => {
                return apply_cors(
                    json_error_response(
                        StatusCode::PAYLOAD_TOO_LARGE,
                        format!(
                            "Request body exceeds {} bytes",
                            controls.max_request_body_bytes
                        ),
                    ),
                    cors,
                );
            }
            Err(err) => {
                let (status, msg) = if is_length_limit_error(&err) {
                    (
                        StatusCode::PAYLOAD_TOO_LARGE,
                        format!(
                            "Request body exceeds {} bytes",
                            controls.max_request_body_bytes
                        ),
                    )
                } else {
                    (
                        StatusCode::BAD_REQUEST,
                        "Failed to read request body".to_string(),
                    )
                };
                return apply_cors(json_error_response(status, msg), cors);
            }
        };
        request = Request::from_parts(parts, Body::from(bytes));
    }

    apply_cors(next.run(request).await, cors)
}

fn security_controls_active(runtime: &SqlctxRuntime, enforce_visibility: bool) -> bool {
    if enforce_visibility {
        return true;
    }
    runtime.graph().models().any(|model| {
        model.security.is_some()
            || !model.invariant_filters.is_empty()
            || !model.required_filters.is_empty()
            || !model.required_filters_or_groups.is_empty()
    })
}

fn resolve_user_attributes(
    state: &AppState,
    headers: &HeaderMap,
) -> Result<Option<JsonMap<String, JsonValue>>, (StatusCode, Json<ErrorResponse>)> {
    if let Some(raw_header) = headers.get(USER_ATTRS_HEADER) {
        if !state.trust_user_header {
            return Err(json_error(
                StatusCode::BAD_REQUEST,
                "X-sqlctx-User header is rejected unless --trust-user-header is enabled",
            ));
        }
        let header_str = raw_header.to_str().map_err(|_| {
            json_error(
                StatusCode::BAD_REQUEST,
                "X-sqlctx-User header must be valid UTF-8",
            )
        })?;
        let parsed: JsonValue = serde_json::from_str(header_str).map_err(|_| {
            json_error(
                StatusCode::BAD_REQUEST,
                "X-sqlctx-User header must be a valid JSON object",
            )
        })?;
        let obj = parsed.as_object().ok_or_else(|| {
            json_error(
                StatusCode::BAD_REQUEST,
                "X-sqlctx-User header must be a JSON object",
            )
        })?;
        let mut merged = state.default_user_attributes.clone().unwrap_or_default();
        for (k, v) in obj {
            merged.insert(k.clone(), v.clone());
        }
        return Ok(Some(merged));
    }
    Ok(state.default_user_attributes.clone())
}

fn evaluate_access_rule(
    access: &AccessRule,
    user_attributes: Option<&JsonMap<String, JsonValue>>,
) -> bool {
    let AccessRule::Expression(source) = access else {
        return matches!(access, AccessRule::Bool(true));
    };
    let mut expression_source = source.trim();
    if expression_source.starts_with("{{") && expression_source.ends_with("}}") {
        expression_source = expression_source[2..expression_source.len() - 2].trim();
    }
    let mut environment = minijinja::Environment::new();
    environment.set_undefined_behavior(minijinja::UndefinedBehavior::Strict);
    let empty = JsonMap::new();
    let attrs = user_attributes.unwrap_or(&empty);
    let Ok(expression) = environment.compile_expression(expression_source) else {
        return false;
    };
    match expression.eval(json!({ "user": attrs })) {
        Ok(result) if !result.is_undefined() => result.is_true(),
        _ => false,
    }
}

fn model_is_accessible(
    model: &Model,
    enforce_visibility: bool,
    user_attributes: Option<&JsonMap<String, JsonValue>>,
) -> bool {
    if enforce_visibility
        && model
            .visibility
            .as_deref()
            .is_some_and(|v| !v.eq_ignore_ascii_case("public"))
    {
        return false;
    }
    if let Some(security) = &model.security {
        if !evaluate_access_rule(&security.access, user_attributes) {
            return false;
        }
    }
    true
}

fn validate_server_filter(filter: &str) -> Result<(), String> {
    let trimmed = filter.trim();
    if trimmed.is_empty() {
        return Err("Filter expression cannot be empty".to_string());
    }
    let dialect = Dialect::get(DialectType::DuckDB);
    let mut tokens = dialect
        .tokenize(trimmed)
        .map_err(|_| "Invalid filter expression".to_string())?;
    if tokens
        .last()
        .is_some_and(|t| t.token_type == TokenType::Eof)
    {
        tokens.pop();
    }
    if tokens.iter().any(|t| t.token_type == TokenType::Semicolon) {
        return Err("Filter contains disallowed SQL: multi-statement input".to_string());
    }
    let wrapped = format!("SELECT 1 WHERE {trimmed}");
    let mut statements = dialect
        .parse(&wrapped)
        .map_err(|_| "Invalid filter expression".to_string())?;
    if statements.len() != 1 {
        return Err("Filter contains disallowed SQL: multi-statement input".to_string());
    }
    let Expression::Select(mut select) = statements.remove(0) else {
        return Err("Filter contains disallowed SQL".to_string());
    };
    let Some(where_clause) = select.where_clause.take() else {
        return Err("Invalid filter expression".to_string());
    };
    select.expressions.clear();
    select.leading_comments.clear();
    select.post_select_comments.clear();
    if *select != Select::new() {
        return Err("Filter contains disallowed SQL clauses".to_string());
    }
    for node in where_clause.this.dfs() {
        if node.is_statement()
            || matches!(
                node,
                Expression::Select(_)
                    | Expression::Union(_)
                    | Expression::Intersect(_)
                    | Expression::Except(_)
                    | Expression::Subquery(_)
                    | Expression::Values(_)
            )
        {
            return Err("Filter contains disallowed SQL".to_string());
        }
    }
    Ok(())
}

fn compile_request(
    runtime: &SqlctxRuntime,
    request: &QueryRequest,
    enforce_visibility: bool,
    user_attributes: Option<JsonMap<String, JsonValue>>,
) -> Result<String, String> {
    let mut filters = request.filters.clone();
    if let Some(where_clause) = &request.where_clause {
        if !where_clause.trim().is_empty() {
            filters.push(where_clause.clone());
        }
    }
    let parameter_values = request
        .parameters
        .iter()
        .map(|(key, value)| {
            serde_yaml::to_value(value)
                .map(|value| (key.clone(), value))
                .map_err(|e| format!("failed to parse query parameter '{key}': {e}"))
        })
        .collect::<Result<HashMap<_, _>, _>>()?;
    let filters = interpolate_query_filters(runtime.graph(), filters, &parameter_values)
        .map_err(|e| format!("failed to interpolate query parameters: {e}"))?;
    for filter in &filters {
        validate_server_filter(filter)?;
    }

    let mut query = SemanticQuery::new()
        .with_dimensions(request.dimensions.clone())
        .with_metrics(request.metrics.clone())
        .with_filters(filters)
        .with_segments(request.segments.clone())
        .with_parameter_values(parameter_values)
        .with_ungrouped(request.ungrouped)
        .with_use_preaggregations(request.use_preaggregations);
    query.timezone = request.timezone.clone();
    query.enforce_visibility = enforce_visibility;
    query.user_attributes = user_attributes;

    if !request.order_by.is_empty() {
        query = query.with_order_by(request.order_by.clone());
    }
    if let Some(limit) = request.limit {
        query = query.with_limit(limit);
    }
    if let Some(offset) = request.offset {
        query = query.with_offset(offset);
    }

    runtime
        .compile(&query)
        .map_err(|e| format!("failed to compile query: {e}"))
}

async fn readyz() -> Json<JsonValue> {
    Json(json!({ "status": "ok" }))
}

async fn health(State(state): State<Arc<AppState>>) -> Json<JsonValue> {
    let payload = state.runtime.loaded_graph_payload();
    Json(json!({
        "status": "ok",
        "version": env!("CARGO_PKG_VERSION"),
        "dialect": "generic",
        "model_count": payload.models.len()
    }))
}

fn model_summary_json(model: &Model, enforce_visibility: bool) -> JsonValue {
    let mut entry = JsonMap::new();
    entry.insert("name".to_string(), json!(model.name));
    entry.insert("table".to_string(), json!(model.table));
    entry.insert(
        "dimensions".to_string(),
        json!(model
            .dimensions
            .iter()
            .filter(|dimension| !enforce_visibility || dimension.public)
            .map(|dimension| dimension.name.clone())
            .collect::<Vec<_>>()),
    );
    entry.insert(
        "metrics".to_string(),
        json!(model
            .metrics
            .iter()
            .filter(|metric| !enforce_visibility || metric.public)
            .map(|metric| metric.name.clone())
            .collect::<Vec<_>>()),
    );
    entry.insert(
        "relationships".to_string(),
        json!(model.relationships.len()),
    );
    JsonValue::Object(entry)
}

fn graph_model_summary_json(model: &Model, enforce_visibility: bool) -> JsonValue {
    let mut entry = match model_summary_json(model, enforce_visibility) {
        JsonValue::Object(entry) => entry,
        _ => JsonMap::new(),
    };
    entry.insert(
        "relationships".to_string(),
        JsonValue::Array(
            model
                .relationships
                .iter()
                .map(|relationship| {
                    json!({
                        "name": relationship.name,
                        "type": enum_json_name(&relationship.r#type)
                            .unwrap_or_else(|| "many_to_one".to_string())
                    })
                })
                .collect(),
        ),
    );
    let visible_segments: Vec<String> = model
        .segments
        .iter()
        .filter(|segment| !enforce_visibility || segment.public)
        .map(|segment| segment.name.clone())
        .collect();
    if !visible_segments.is_empty() {
        entry.insert("segments".to_string(), json!(visible_segments));
    }
    if let Some(description) = &model.description {
        entry.insert("description".to_string(), json!(description));
    }
    if !model.primary_key.is_empty()
        && (!enforce_visibility
            || model
                .dimensions
                .iter()
                .find(|d| d.name == model.primary_key)
                .is_none_or(|d| d.public))
    {
        entry.insert("primary_key".to_string(), json!(model.primary_key));
    }
    if let Some(default_time_dimension) = &model.default_time_dimension {
        if !enforce_visibility
            || model
                .dimensions
                .iter()
                .find(|d| d.name == *default_time_dimension)
                .is_none_or(|d| d.public)
        {
            entry.insert(
                "default_time_dimension".to_string(),
                json!(default_time_dimension),
            );
        }
    }
    JsonValue::Object(entry)
}

fn dimension_json(dimension: &sqlctx::Dimension) -> JsonValue {
    let mut entry = JsonMap::new();
    entry.insert("name".to_string(), json!(dimension.name));
    entry.insert(
        "type".to_string(),
        json!(enum_json_name(&dimension.r#type).unwrap_or_else(|| "categorical".to_string())),
    );
    entry.insert("sql".to_string(), json!(dimension.sql));
    entry.insert("public".to_string(), json!(dimension.public));
    if let Some(description) = &dimension.description {
        entry.insert("description".to_string(), json!(description));
    }
    if let Some(label) = &dimension.label {
        entry.insert("label".to_string(), json!(label));
    }
    if let Some(granularity) = &dimension.granularity {
        entry.insert("granularity".to_string(), json!(granularity));
    }
    if let Some(supported_granularities) = &dimension.supported_granularities {
        entry.insert(
            "supported_granularities".to_string(),
            json!(supported_granularities),
        );
    }
    if let Some(format) = &dimension.format {
        entry.insert("format".to_string(), json!(format));
    }
    if let Some(value_format_name) = &dimension.value_format_name {
        entry.insert("value_format_name".to_string(), json!(value_format_name));
    }
    if let Some(parent) = &dimension.parent {
        entry.insert("parent".to_string(), json!(parent));
    }
    JsonValue::Object(entry)
}

fn segment_json(segment: &sqlctx::Segment) -> JsonValue {
    let mut entry = JsonMap::new();
    entry.insert("name".to_string(), json!(segment.name));
    entry.insert("sql".to_string(), json!(segment.sql));
    if let Some(description) = &segment.description {
        entry.insert("description".to_string(), json!(description));
    }
    if !segment.public {
        entry.insert("public".to_string(), json!(false));
    }
    JsonValue::Object(entry)
}

fn model_detail_json(
    model: &Model,
    model_map: &HashMap<&str, &Model>,
    enforce_visibility: bool,
) -> JsonValue {
    let mut entry = JsonMap::new();
    entry.insert("name".to_string(), json!(model.name));
    entry.insert("table".to_string(), json!(model.table));
    if !enforce_visibility
        || model
            .dimensions
            .iter()
            .find(|d| d.name == model.primary_key)
            .is_none_or(|d| d.public)
    {
        entry.insert("primary_key".to_string(), json!(model.primary_key));
    }
    entry.insert(
        "dimensions".to_string(),
        JsonValue::Array(
            model
                .dimensions
                .iter()
                .filter(|dimension| !enforce_visibility || dimension.public)
                .map(dimension_json)
                .collect(),
        ),
    );
    entry.insert(
        "metrics".to_string(),
        JsonValue::Array(
            model
                .metrics
                .iter()
                .filter(|metric| !enforce_visibility || metric.public)
                .map(metric_json)
                .collect(),
        ),
    );
    entry.insert(
        "relationships".to_string(),
        JsonValue::Array(
            model
                .relationships
                .iter()
                .filter(|rel| model_map.contains_key(rel.related_model()))
                .map(|relationship| relationship_json(model, relationship, model_map))
                .collect(),
        ),
    );
    let visible_segments: Vec<JsonValue> = model
        .segments
        .iter()
        .filter(|segment| !enforce_visibility || segment.public)
        .map(segment_json)
        .collect();
    if !visible_segments.is_empty() {
        entry.insert("segments".to_string(), JsonValue::Array(visible_segments));
    }
    if let Some(description) = &model.description {
        entry.insert("description".to_string(), json!(description));
    }
    if let Some(sql) = &model.sql {
        entry.insert("sql".to_string(), json!(sql));
    }
    if let Some(default_time_dimension) = &model.default_time_dimension {
        if !enforce_visibility
            || model
                .dimensions
                .iter()
                .find(|d| d.name == *default_time_dimension)
                .is_none_or(|d| d.public)
        {
            entry.insert(
                "default_time_dimension".to_string(),
                json!(default_time_dimension),
            );
        }
    }
    if let Some(default_grain) = &model.default_grain {
        entry.insert("default_grain".to_string(), json!(default_grain));
    }
    JsonValue::Object(entry)
}

async fn list_models(
    State(state): State<Arc<AppState>>,
    headers: HeaderMap,
) -> Result<Json<JsonValue>, (StatusCode, Json<ErrorResponse>)> {
    let user_attrs = resolve_user_attributes(&state, &headers)?;
    let payload = state.runtime.loaded_graph_payload();
    let models = payload
        .models
        .iter()
        .filter(|model| model_is_accessible(model, state.enforce_visibility, user_attrs.as_ref()))
        .map(|model| model_summary_json(model, state.enforce_visibility))
        .collect();
    Ok(Json(JsonValue::Array(models)))
}

async fn get_model(
    State(state): State<Arc<AppState>>,
    headers: HeaderMap,
    Path(model_name): Path<String>,
) -> Result<Json<JsonValue>, (StatusCode, Json<ErrorResponse>)> {
    let user_attrs = resolve_user_attributes(&state, &headers)?;
    let payload = state.runtime.loaded_graph_payload();
    let model_map: HashMap<&str, &Model> = payload
        .models
        .iter()
        .filter(|model| model_is_accessible(model, state.enforce_visibility, user_attrs.as_ref()))
        .map(|model| (model.name.as_str(), model))
        .collect();
    let Some(model) = model_map.get(model_name.as_str()) else {
        return Err(json_error(
            StatusCode::NOT_FOUND,
            format!("model not found: {model_name}"),
        ));
    };

    Ok(Json(model_detail_json(
        model,
        &model_map,
        state.enforce_visibility,
    )))
}

async fn get_models(
    State(state): State<Arc<AppState>>,
    headers: HeaderMap,
    Json(request): Json<GetModelsRequest>,
) -> Result<Json<JsonValue>, (StatusCode, Json<ErrorResponse>)> {
    let user_attrs = resolve_user_attributes(&state, &headers)?;
    let payload = state.runtime.loaded_graph_payload();
    let model_map: HashMap<&str, &Model> = payload
        .models
        .iter()
        .filter(|model| model_is_accessible(model, state.enforce_visibility, user_attrs.as_ref()))
        .map(|model| (model.name.as_str(), model))
        .collect();

    let mut seen = std::collections::HashSet::new();
    let mut details = Vec::new();
    for model_name in &request.model_names {
        if !seen.insert(model_name.as_str()) {
            continue;
        }
        let Some(model) = model_map.get(model_name.as_str()) else {
            continue;
        };

        details.push(model_detail_json(
            model,
            &model_map,
            state.enforce_visibility,
        ));
    }

    Ok(Json(JsonValue::Array(details)))
}

fn graph_payload(
    runtime: &SqlctxRuntime,
    enforce_visibility: bool,
    user_attributes: Option<&JsonMap<String, JsonValue>>,
) -> JsonValue {
    let payload = runtime.loaded_graph_payload();
    let accessible_models: Vec<&Model> = payload
        .models
        .iter()
        .filter(|model| model_is_accessible(model, enforce_visibility, user_attributes))
        .collect();
    let models = accessible_models
        .iter()
        .map(|model| graph_model_summary_json(model, enforce_visibility))
        .collect::<Vec<_>>();
    let graph_metrics = payload
        .top_level_metrics
        .iter()
        .filter(|metric| !enforce_visibility || metric.public)
        .map(metric_json)
        .collect::<Vec<_>>();

    let model_names = accessible_models
        .iter()
        .map(|model| model.name.clone())
        .collect::<Vec<_>>();
    let mut joinable_pairs = Vec::new();
    for (idx, left_name) in model_names.iter().enumerate() {
        for right_name in model_names.iter().skip(idx + 1) {
            if let Ok(path) = runtime.find_join_path(left_name, right_name) {
                joinable_pairs.push(json!({
                    "from": left_name,
                    "to": right_name,
                    "hops": path.steps.len()
                }));
            }
        }
    }

    let mut result = JsonMap::new();
    result.insert("models".to_string(), JsonValue::Array(models));
    result.insert(
        "joinable_pairs".to_string(),
        JsonValue::Array(joinable_pairs),
    );
    if !graph_metrics.is_empty() {
        result.insert("graph_metrics".to_string(), JsonValue::Array(graph_metrics));
    }
    JsonValue::Object(result)
}

async fn graph(
    State(state): State<Arc<AppState>>,
    headers: HeaderMap,
) -> Result<Json<JsonValue>, (StatusCode, Json<ErrorResponse>)> {
    let user_attrs = resolve_user_attributes(&state, &headers)?;
    Ok(Json(graph_payload(
        &state.runtime,
        state.enforce_visibility,
        user_attrs.as_ref(),
    )))
}

fn describe_payload(
    runtime: &SqlctxRuntime,
    enforce_visibility: bool,
    user_attributes: Option<&JsonMap<String, JsonValue>>,
) -> JsonValue {
    let payload = runtime.loaded_graph_payload();
    let accessible_models: Vec<&Model> = payload
        .models
        .iter()
        .filter(|model| model_is_accessible(model, enforce_visibility, user_attributes))
        .collect();
    let model_map: HashMap<&str, &Model> = accessible_models
        .iter()
        .map(|model| (model.name.as_str(), *model))
        .collect();
    let models = accessible_models
        .iter()
        .map(|model| model_detail_json(model, &model_map, enforce_visibility))
        .collect::<Vec<_>>();
    let metrics = payload
        .top_level_metrics
        .iter()
        .filter(|metric| !enforce_visibility || metric.public)
        .map(metric_json)
        .collect::<Vec<_>>();

    json!({
        "models": models,
        "metrics": metrics,
        "dialect": "generic",
        "import_warnings": []
    })
}

async fn describe(
    State(state): State<Arc<AppState>>,
    headers: HeaderMap,
) -> Result<Json<JsonValue>, (StatusCode, Json<ErrorResponse>)> {
    let user_attrs = resolve_user_attributes(&state, &headers)?;
    Ok(Json(describe_payload(
        &state.runtime,
        state.enforce_visibility,
        user_attrs.as_ref(),
    )))
}

async fn compile_query(
    State(state): State<Arc<AppState>>,
    headers: HeaderMap,
    Json(request): Json<QueryRequest>,
) -> Result<Json<JsonValue>, (StatusCode, Json<ErrorResponse>)> {
    let user_attrs = resolve_user_attributes(&state, &headers)?;
    let sql = compile_request(
        &state.runtime,
        &request,
        state.enforce_visibility,
        user_attrs,
    )
    .map_err(|message| json_error(StatusCode::BAD_REQUEST, message))?;
    Ok(Json(json!({ "sql": sql })))
}

async fn run_query(
    State(state): State<Arc<AppState>>,
    Query(format_params): Query<ResponseFormatParams>,
    headers: HeaderMap,
    Json(request): Json<QueryRequest>,
) -> Result<Response, (StatusCode, Json<ErrorResponse>)> {
    let response_format = resolve_response_format(&format_params, &headers)?;
    let user_attrs = resolve_user_attributes(&state, &headers)?;
    let sql = compile_request(
        &state.runtime,
        &request,
        state.enforce_visibility,
        user_attrs,
    )
    .map_err(|message| json_error(StatusCode::BAD_REQUEST, message))?;
    execute_sql_response(&state, sql, None, "/query/run", response_format).await
}

async fn compile_sql(
    State(state): State<Arc<AppState>>,
    headers: HeaderMap,
    Json(request): Json<SQLRequest>,
) -> Result<Json<JsonValue>, (StatusCode, Json<ErrorResponse>)> {
    let user_attrs = resolve_user_attributes(&state, &headers)?;
    let query = normalize_sql(&request.query)
        .map_err(|message| json_error(StatusCode::BAD_REQUEST, message))?;
    let sql = state
        .runtime
        .rewrite_with_context(&query, user_attrs.as_ref(), state.enforce_visibility)
        .map_err(|e| {
            json_error(
                StatusCode::BAD_REQUEST,
                format!("failed to rewrite SQL: {e}"),
            )
        })?;
    Ok(Json(json!({ "sql": sql })))
}

async fn run_sql(
    State(state): State<Arc<AppState>>,
    Query(format_params): Query<ResponseFormatParams>,
    headers: HeaderMap,
    Json(request): Json<SQLRequest>,
) -> Result<Response, (StatusCode, Json<ErrorResponse>)> {
    let response_format = resolve_response_format(&format_params, &headers)?;
    let user_attrs = resolve_user_attributes(&state, &headers)?;
    let original_sql = normalize_sql(&request.query)
        .map_err(|message| json_error(StatusCode::BAD_REQUEST, message))?;
    sqlctx::sql::require_query_only_sql(&original_sql)
        .map_err(|message| json_error(StatusCode::BAD_REQUEST, message))?;
    let sql = state
        .runtime
        .rewrite_with_context(&original_sql, user_attrs.as_ref(), state.enforce_visibility)
        .map_err(|e| {
            json_error(
                StatusCode::BAD_REQUEST,
                format!("failed to rewrite SQL: {e}"),
            )
        })?;
    execute_sql_response(&state, sql, Some(original_sql), "/sql", response_format).await
}

async fn run_raw_sql(
    State(state): State<Arc<AppState>>,
    Query(format_params): Query<ResponseFormatParams>,
    headers: HeaderMap,
    Json(request): Json<SQLRequest>,
) -> Result<Response, (StatusCode, Json<ErrorResponse>)> {
    if security_controls_active(&state.runtime, state.enforce_visibility) {
        return Err(json_error(
            StatusCode::FORBIDDEN,
            "Raw SQL execution (/raw) is disabled when security policies, required filters, or visibility enforcement are active",
        ));
    }
    let response_format = resolve_response_format(&format_params, &headers)?;
    let sql = normalize_sql(&request.query)
        .map_err(|message| json_error(StatusCode::BAD_REQUEST, message))?;
    execute_sql_response(&state, sql, None, "/raw", response_format).await
}

#[cfg(feature = "runtime-server-adbc")]
fn sanitize_adbc_error(
    err: &sqlctx::SqlctxError,
    state: &AppState,
) -> (StatusCode, Json<ErrorResponse>) {
    let raw = err.to_string();
    let redacted = if let Some(uri) = state.adbc_uri.as_deref() {
        raw.replace(uri, &redact_uri_for_log(uri))
    } else {
        raw
    };
    eprintln!("sqlctx-server ADBC execution error: {redacted}");
    if redacted.contains("exceeded max") {
        json_error(
            StatusCode::PAYLOAD_TOO_LARGE,
            "Query result exceeded configured row or byte limit",
        )
    } else {
        json_error(StatusCode::INTERNAL_SERVER_ERROR, "Query execution failed")
    }
}

#[cfg(feature = "runtime-server-adbc")]
async fn run_blocking_with_timeout<T: Send + 'static>(
    timeout: Duration,
    work: impl FnOnce() -> T + Send + 'static,
) -> Result<T, (StatusCode, Json<ErrorResponse>)> {
    let (done_tx, done_rx) = std::sync::mpsc::sync_channel(1);
    tokio::task::spawn_blocking(move || {
        let _ = done_tx.send(work());
    });
    tokio::task::spawn_blocking(move || match done_rx.recv_timeout(timeout) {
        Ok(value) => Ok(value),
        Err(std::sync::mpsc::RecvTimeoutError::Timeout) => Err(json_error(
            StatusCode::GATEWAY_TIMEOUT,
            "Query execution timed out",
        )),
        Err(std::sync::mpsc::RecvTimeoutError::Disconnected) => Err(json_error(
            StatusCode::INTERNAL_SERVER_ERROR,
            "Query execution terminated unexpectedly",
        )),
    })
    .await
    .map_err(|_| {
        json_error(
            StatusCode::INTERNAL_SERVER_ERROR,
            "Query execution terminated unexpectedly",
        )
    })?
}

async fn execute_sql_response(
    state: &AppState,
    sql: String,
    original_sql: Option<String>,
    route_name: &str,
    response_format: ResponseFormat,
) -> Result<Response, (StatusCode, Json<ErrorResponse>)> {
    sqlctx::sql::require_query_only_sql(&sql)
        .map_err(|message| json_error(StatusCode::BAD_REQUEST, message))?;
    match response_format {
        ResponseFormat::Json => execute_sql_json(state, sql, original_sql, route_name)
            .await
            .map(IntoResponse::into_response),
        ResponseFormat::Arrow(ArrowTransport::Buffered) => {
            execute_sql_arrow(state, sql, route_name).await
        }
        ResponseFormat::Arrow(ArrowTransport::Chunked) => {
            execute_sql_arrow_chunked(state, sql, route_name).await
        }
    }
}

async fn execute_sql_arrow(
    state: &AppState,
    sql: String,
    route_name: &str,
) -> Result<Response, (StatusCode, Json<ErrorResponse>)> {
    let _ = route_name;
    #[cfg(not(feature = "runtime-server-adbc"))]
    {
        let _ = (state, sql);
        return Err(json_error(
            StatusCode::BAD_REQUEST,
            format!(
                "ADBC execution support is not enabled. Rebuild with feature 'runtime-server-adbc' to use {route_name}."
            ),
        ));
    }

    #[cfg(feature = "runtime-server-adbc")]
    {
        let Some(driver) = state.adbc_driver.clone() else {
            return Err(json_error(
                StatusCode::BAD_REQUEST,
                "ADBC driver is not configured. Set SQLCTX_SERVER_ADBC_DRIVER or pass --driver.",
            ));
        };

        let permit = state
            .adbc_semaphore
            .clone()
            .try_acquire_owned()
            .map_err(|_| {
                json_error(
                    StatusCode::SERVICE_UNAVAILABLE,
                    "Too many concurrent queries; retry later",
                )
            })?;
        let request = AdbcExecutionRequest {
            driver,
            sql,
            uri: state.adbc_uri.clone(),
            entrypoint: state.adbc_entrypoint.clone(),
            database_options: state.database_options.clone(),
            connection_options: state.connection_options.clone(),
        };
        let max_rows = Some(state.max_result_rows);
        let max_bytes = Some(state.max_result_bytes);
        let timeout = Duration::from_secs(state.query_timeout_secs.max(1));

        let result = run_blocking_with_timeout(timeout, move || {
            let _permit = permit;
            let mut bytes = Vec::new();
            let row_count = request.stream_arrow_ipc(
                max_rows,
                max_bytes,
                || {},
                |chunk| {
                    bytes.extend_from_slice(&chunk);
                    Ok(())
                },
            )?;
            Ok::<_, sqlctx::SqlctxError>((bytes, row_count))
        })
        .await?
        .map_err(|e| sanitize_adbc_error(&e, state))?;

        Ok(arrow_response(result.0, result.1))
    }
}

async fn execute_sql_arrow_chunked(
    state: &AppState,
    sql: String,
    route_name: &str,
) -> Result<Response, (StatusCode, Json<ErrorResponse>)> {
    let _ = route_name;
    #[cfg(not(feature = "runtime-server-adbc"))]
    {
        let _ = (state, sql);
        return Err(json_error(
            StatusCode::BAD_REQUEST,
            format!(
                "ADBC execution support is not enabled. Rebuild with feature 'runtime-server-adbc' to use {route_name}."
            ),
        ));
    }

    #[cfg(feature = "runtime-server-adbc")]
    {
        let Some(driver) = state.adbc_driver.clone() else {
            return Err(json_error(
                StatusCode::BAD_REQUEST,
                "ADBC driver is not configured. Set SQLCTX_SERVER_ADBC_DRIVER or pass --driver.",
            ));
        };

        let permit = state
            .adbc_semaphore
            .clone()
            .try_acquire_owned()
            .map_err(|_| {
                json_error(
                    StatusCode::SERVICE_UNAVAILABLE,
                    "Too many concurrent queries; retry later",
                )
            })?;

        let request = AdbcExecutionRequest {
            driver,
            sql,
            uri: state.adbc_uri.clone(),
            entrypoint: state.adbc_entrypoint.clone(),
            database_options: state.database_options.clone(),
            connection_options: state.connection_options.clone(),
        };
        let max_rows = Some(state.max_result_rows);
        let max_bytes = Some(state.max_result_bytes);
        let timeout = Duration::from_secs(state.query_timeout_secs.max(1));
        arrow_chunked_response(state, timeout, move |ready, chunk, cancellation| {
            let _permit = permit;
            request.stream_arrow_ipc_cancellable(max_rows, max_bytes, ready, chunk, cancellation)
        })
        .await
    }
}

async fn execute_sql_json(
    state: &AppState,
    sql: String,
    original_sql: Option<String>,
    route_name: &str,
) -> Result<Json<JsonValue>, (StatusCode, Json<ErrorResponse>)> {
    let _ = route_name;
    #[cfg(not(feature = "runtime-server-adbc"))]
    {
        let _ = (state, sql, original_sql);
        return Err(json_error(
            StatusCode::BAD_REQUEST,
            format!(
                "ADBC execution support is not enabled. Rebuild with feature 'runtime-server-adbc' to use {route_name}."
            ),
        ));
    }

    #[cfg(feature = "runtime-server-adbc")]
    {
        let Some(driver) = state.adbc_driver.clone() else {
            return Err(json_error(
                StatusCode::BAD_REQUEST,
                "ADBC driver is not configured. Set SQLCTX_SERVER_ADBC_DRIVER or pass --driver.",
            ));
        };

        let permit = state
            .adbc_semaphore
            .clone()
            .try_acquire_owned()
            .map_err(|_| {
                json_error(
                    StatusCode::SERVICE_UNAVAILABLE,
                    "Too many concurrent queries; retry later",
                )
            })?;
        let request = AdbcExecutionRequest {
            driver,
            sql: sql.clone(),
            uri: state.adbc_uri.clone(),
            entrypoint: state.adbc_entrypoint.clone(),
            database_options: state.database_options.clone(),
            connection_options: state.connection_options.clone(),
        };
        let max_rows = Some(state.max_result_rows);
        let max_bytes = Some(state.max_result_bytes);
        let timeout = Duration::from_secs(state.query_timeout_secs.max(1));

        let result = run_blocking_with_timeout(timeout, move || {
            let _permit = permit;
            request.execute_bounded(max_rows, max_bytes)
        })
        .await?
        .map_err(|e| sanitize_adbc_error(&e, state))?;

        let rows = adbc_rows_to_json_rows(&result.columns, &result.rows);
        let mut response = JsonMap::new();
        response.insert("sql".to_string(), json!(sql));
        if let Some(original_sql) = original_sql {
            response.insert("original_sql".to_string(), json!(original_sql));
        }
        response.insert("row_count".to_string(), json!(rows.len()));
        response.insert("rows".to_string(), JsonValue::Array(rows));
        let response = JsonValue::Object(response);
        sqlctx::AdbcExecutionResult::check_json_size(&response, state.max_result_bytes)
            .map_err(|e| sanitize_adbc_error(&e, state))?;
        Ok(Json(response))
    }
}

#[cfg(feature = "runtime-server-adbc")]
fn adbc_rows_to_json_rows(columns: &[String], rows: &[Vec<AdbcValue>]) -> Vec<JsonValue> {
    rows.iter()
        .map(|row| {
            let mut row_map = JsonMap::new();
            for (idx, column) in columns.iter().enumerate() {
                let value = row
                    .get(idx)
                    .map(adbc_value_to_json)
                    .unwrap_or(JsonValue::Null);
                row_map.insert(column.clone(), value);
            }
            JsonValue::Object(row_map)
        })
        .collect()
}

fn normalize_sql(sql: &str) -> Result<String, String> {
    let mut normalized = sql.trim().to_string();
    if normalized.is_empty() {
        return Err("SQL query cannot be empty".to_string());
    }
    while normalized.ends_with(';') {
        normalized.pop();
        normalized = normalized.trim_end().to_string();
    }
    if has_unquoted_semicolon(&normalized) {
        return Err("Only one SQL statement is allowed".to_string());
    }
    Ok(normalized)
}

fn has_unquoted_semicolon(sql: &str) -> bool {
    let dialect = Dialect::get(DialectType::DuckDB);
    match dialect.tokenize(sql) {
        Ok(mut tokens) => {
            if tokens
                .last()
                .is_some_and(|t| t.token_type == TokenType::Eof)
            {
                tokens.pop();
            }
            tokens.iter().any(|t| t.token_type == TokenType::Semicolon)
        }
        Err(_) => true,
    }
}

fn parse_bool_flag(name: &str, value: &str) -> Result<bool, String> {
    match value.trim().to_ascii_lowercase().as_str() {
        "true" | "1" | "yes" => Ok(true),
        "false" | "0" | "no" => Ok(false),
        other => Err(format!("{name} expects a boolean value, got '{other}'")),
    }
}

fn load_user_attrs_file(path: &str) -> Result<JsonMap<String, JsonValue>, String> {
    let content = std::fs::read_to_string(path)
        .map_err(|e| format!("failed to read user attributes file '{path}': {e}"))?;
    let parsed: JsonValue = serde_json::from_str(&content)
        .or_else(|_| serde_yaml::from_str(&content))
        .map_err(|e| format!("failed to parse user attributes file '{path}': {e}"))?;
    parsed
        .as_object()
        .cloned()
        .ok_or_else(|| format!("user attributes file '{path}' must contain a JSON/YAML object"))
}

fn parse_config() -> Result<ServerConfig, String> {
    let mut models_path: Option<String> = None;
    let mut bind = env::var("SQLCTX_SERVER_BIND")
        .ok()
        .unwrap_or_else(|| "127.0.0.1:4543".to_string());
    let mut auth_token = env::var("SQLCTX_SERVER_AUTH_TOKEN").ok();
    let mut cors_origins = env::var("SQLCTX_SERVER_CORS_ORIGINS")
        .ok()
        .map(|value| {
            value
                .split(',')
                .map(str::trim)
                .filter(|value| !value.is_empty())
                .map(ToString::to_string)
                .collect::<Vec<_>>()
        })
        .unwrap_or_default();
    let mut max_request_body_bytes = env::var("SQLCTX_SERVER_MAX_REQUEST_BODY_BYTES")
        .ok()
        .and_then(|value| value.parse::<usize>().ok())
        .unwrap_or(1024 * 1024);
    let mut enforce_visibility = match env::var("SQLCTX_SERVER_ENFORCE_VISIBILITY") {
        Ok(value) => parse_bool_flag("SQLCTX_SERVER_ENFORCE_VISIBILITY", &value)?,
        Err(_) => false,
    };
    let mut trust_user_header = match env::var("SQLCTX_SERVER_TRUST_USER_HEADER") {
        Ok(value) => parse_bool_flag("SQLCTX_SERVER_TRUST_USER_HEADER", &value)?,
        Err(_) => false,
    };
    let mut user_attrs_file = env::var("SQLCTX_SERVER_USER_ATTRS_FILE").ok();
    let mut max_concurrent_queries = env::var("SQLCTX_SERVER_MAX_CONCURRENT_QUERIES")
        .ok()
        .and_then(|value| value.parse::<usize>().ok())
        .unwrap_or(DEFAULT_MAX_CONCURRENT_QUERIES);
    let mut query_timeout_secs = env::var("SQLCTX_SERVER_QUERY_TIMEOUT_SECS")
        .ok()
        .and_then(|value| value.parse::<u64>().ok())
        .unwrap_or(DEFAULT_QUERY_TIMEOUT_SECS);
    let mut max_result_rows = env::var("SQLCTX_SERVER_MAX_RESULT_ROWS")
        .ok()
        .and_then(|value| value.parse::<usize>().ok())
        .unwrap_or(DEFAULT_MAX_RESULT_ROWS);
    let mut max_result_bytes = env::var("SQLCTX_SERVER_MAX_RESULT_BYTES")
        .ok()
        .and_then(|value| value.parse::<usize>().ok())
        .unwrap_or(DEFAULT_MAX_RESULT_BYTES);
    let mut adbc_driver = env::var("SQLCTX_SERVER_ADBC_DRIVER")
        .ok()
        .or_else(|| env::var("SQLCTX_MCP_ADBC_DRIVER").ok());
    let mut adbc_uri = env::var("SQLCTX_SERVER_ADBC_URI")
        .ok()
        .or_else(|| env::var("SQLCTX_MCP_ADBC_URI").ok());
    let mut adbc_entrypoint = env::var("SQLCTX_SERVER_ADBC_ENTRYPOINT")
        .ok()
        .or_else(|| env::var("SQLCTX_MCP_ADBC_ENTRYPOINT").ok());
    let mut database_options: Vec<DatabaseOption> = Vec::new();
    let mut connection_options: Vec<ConnectionOption> = Vec::new();
    if let Ok(env_dbopts) =
        env::var("SQLCTX_SERVER_ADBC_DBOPTS").or_else(|_| env::var("SQLCTX_ADBC_DBOPTS"))
    {
        database_options.extend(parse_database_options(&env_dbopts)?);
    }
    if let Ok(env_connopts) =
        env::var("SQLCTX_SERVER_ADBC_CONNOPTS").or_else(|_| env::var("SQLCTX_ADBC_CONNOPTS"))
    {
        connection_options.extend(parse_connection_options(&env_connopts)?);
    }

    let mut args = env::args().skip(1);
    while let Some(arg) = args.next() {
        let (flag, inline_value) = match arg.split_once('=') {
            Some((k, v)) if k.starts_with("--") => (k, Some(v)),
            _ => (arg.as_str(), None),
        };
        let mut take_value = |flag_name: &str| -> Result<String, String> {
            if let Some(v) = inline_value {
                Ok(v.to_string())
            } else {
                args.next()
                    .ok_or_else(|| format!("{flag_name} requires a value"))
            }
        };
        match flag {
            "--models" => {
                models_path = Some(take_value("--models")?);
            }
            "--bind" => {
                bind = take_value("--bind")?;
            }
            "--auth-token" => {
                auth_token = Some(take_value("--auth-token")?);
            }
            "--cors-origin" => {
                cors_origins.push(take_value("--cors-origin")?);
            }
            "--max-request-body-bytes" => {
                let value = take_value("--max-request-body-bytes")?;
                max_request_body_bytes = value
                    .parse::<usize>()
                    .map_err(|_| "--max-request-body-bytes must be an integer".to_string())?;
            }
            "--enforce-visibility" => {
                enforce_visibility = match inline_value {
                    Some(v) => parse_bool_flag("--enforce-visibility", v)?,
                    None => true,
                };
            }
            "--trust-user-header" => {
                trust_user_header = match inline_value {
                    Some(v) => parse_bool_flag("--trust-user-header", v)?,
                    None => true,
                };
            }
            "--user-attrs-file" => {
                user_attrs_file = Some(take_value("--user-attrs-file")?);
            }
            "--max-concurrent-queries" => {
                let value = take_value("--max-concurrent-queries")?;
                max_concurrent_queries = value
                    .parse::<usize>()
                    .map_err(|_| "--max-concurrent-queries must be an integer".to_string())?;
            }
            "--query-timeout-secs" => {
                let value = take_value("--query-timeout-secs")?;
                query_timeout_secs = value
                    .parse::<u64>()
                    .map_err(|_| "--query-timeout-secs must be an integer".to_string())?;
            }
            "--max-result-rows" => {
                let value = take_value("--max-result-rows")?;
                max_result_rows = value
                    .parse::<usize>()
                    .map_err(|_| "--max-result-rows must be an integer".to_string())?;
            }
            "--max-result-bytes" => {
                let value = take_value("--max-result-bytes")?;
                max_result_bytes = value
                    .parse::<usize>()
                    .map_err(|_| "--max-result-bytes must be an integer".to_string())?;
            }
            "--driver" => {
                adbc_driver = Some(take_value("--driver")?);
            }
            "--uri" => {
                adbc_uri = Some(take_value("--uri")?);
            }
            "--entrypoint" => {
                adbc_entrypoint = Some(take_value("--entrypoint")?);
            }
            "--dbopt" => {
                let value = take_value("--dbopt")?;
                database_options.extend(parse_database_options(&value)?);
            }
            "--connopt" => {
                let value = take_value("--connopt")?;
                connection_options.extend(parse_connection_options(&value)?);
            }
            "--help" | "-h" => {
                return Err(
                    "Usage: sqlctx-server [--models <path>] [--bind <host:port>] [--auth-token <token>] [--cors-origin <origin>] [--max-request-body-bytes <bytes>] [--enforce-visibility] [--trust-user-header] [--user-attrs-file <path>] [--max-concurrent-queries <n>] [--query-timeout-secs <secs>] [--max-result-rows <n>] [--max-result-bytes <bytes>] [--driver <adbc_driver>] [--uri <adbc_uri>] [--entrypoint <driver_entrypoint>] [--dbopt <k=v[,k=v...]>] [--connopt <k=v[,k=v...]>]".to_string()
                );
            }
            unknown => {
                return Err(format!(
                    "unknown argument: {unknown}. Use --help for usage."
                ));
            }
        }
    }

    if let Some(ref token) = auth_token {
        if token.trim().is_empty() {
            return Err("auth token cannot be empty".to_string());
        }
    }
    if trust_user_header && auth_token.is_none() {
        return Err(
            "--trust-user-header requires --auth-token (or SQLCTX_SERVER_AUTH_TOKEN) to be configured"
                .to_string(),
        );
    }
    if max_concurrent_queries == 0 {
        return Err("--max-concurrent-queries must be at least 1".to_string());
    }
    if query_timeout_secs == 0 {
        return Err("--query-timeout-secs must be at least 1".to_string());
    }
    let user_attributes = match user_attrs_file {
        Some(path) => Some(load_user_attrs_file(&path)?),
        None => None,
    };

    let models_path = models_path
        .or_else(|| env::var("SQLCTX_SERVER_MODELS").ok())
        .unwrap_or_else(|| ".".to_string());

    Ok(ServerConfig {
        models_path,
        bind,
        auth_token,
        cors_origins,
        max_request_body_bytes,
        enforce_visibility,
        trust_user_header,
        user_attributes,
        adbc_driver,
        adbc_uri,
        adbc_entrypoint,
        database_options,
        connection_options,
        max_concurrent_queries,
        query_timeout_secs,
        max_result_rows,
        max_result_bytes,
    })
}

fn parse_kv_pairs(input: &str, option_name: &str) -> Result<Vec<(String, String)>, String> {
    let mut pairs = Vec::new();
    for fragment in input
        .split(',')
        .map(str::trim)
        .filter(|item| !item.is_empty())
    {
        let (key, value) = fragment
            .split_once('=')
            .ok_or_else(|| format!("{option_name} expects key=value, got '{fragment}'"))?;
        if key.trim().is_empty() {
            return Err(format!("{option_name} key cannot be empty: '{fragment}'"));
        }
        pairs.push((key.trim().to_string(), value.to_string()));
    }
    if pairs.is_empty() {
        return Err(format!("{option_name} expects key=value pairs"));
    }
    Ok(pairs)
}

#[cfg(feature = "runtime-server-adbc")]
fn parse_option_value(value: &str) -> OptionValue {
    if let Some(rest) = value.strip_prefix("int:") {
        if let Ok(parsed) = rest.parse::<i64>() {
            return OptionValue::Int(parsed);
        }
    }
    if let Some(rest) = value.strip_prefix("float:") {
        if let Ok(parsed) = rest.parse::<f64>() {
            if parsed.is_finite() {
                return OptionValue::Double(parsed);
            }
        }
    }
    if let Some(rest) = value.strip_prefix("str:") {
        return OptionValue::String(rest.to_string());
    }
    // Keep bare values as strings so numeric-looking credentials (e.g. passwords/tokens)
    // are never silently coerced to integer/double ADBC options.
    OptionValue::String(value.to_string())
}

#[cfg(not(feature = "runtime-server-adbc"))]
fn parse_option_value(value: &str) -> String {
    value.to_string()
}

fn parse_database_options(input: &str) -> Result<Vec<DatabaseOption>, String> {
    let mut parsed = Vec::new();
    for (key, raw_value) in parse_kv_pairs(input, "--dbopt")? {
        #[cfg(feature = "runtime-server-adbc")]
        parsed.push((
            OptionDatabase::from(key.as_str()),
            parse_option_value(&raw_value),
        ));
        #[cfg(not(feature = "runtime-server-adbc"))]
        parsed.push((key, parse_option_value(&raw_value)));
    }
    Ok(parsed)
}

fn parse_connection_options(input: &str) -> Result<Vec<ConnectionOption>, String> {
    let mut parsed = Vec::new();
    for (key, raw_value) in parse_kv_pairs(input, "--connopt")? {
        #[cfg(feature = "runtime-server-adbc")]
        parsed.push((
            OptionConnection::from(key.as_str()),
            parse_option_value(&raw_value),
        ));
        #[cfg(not(feature = "runtime-server-adbc"))]
        parsed.push((key, parse_option_value(&raw_value)));
    }
    Ok(parsed)
}

fn load_runtime(models_path: &str) -> Result<SqlctxRuntime, String> {
    let path = PathBuf::from(models_path);
    if path.is_dir() {
        return SqlctxRuntime::from_directory(path)
            .map_err(|e| format!("failed to load models from directory '{models_path}': {e}"));
    }
    if path.is_file() {
        return SqlctxRuntime::from_file(path)
            .map_err(|e| format!("failed to load models from file '{models_path}': {e}"));
    }
    Err(format!(
        "models path '{models_path}' is not a readable file or directory"
    ))
}

fn enum_json_name<T: serde::Serialize>(value: &T) -> Option<String> {
    serde_json::to_value(value)
        .ok()
        .and_then(|value| value.as_str().map(ToString::to_string))
}

fn metric_json(metric: &Metric) -> JsonValue {
    let mut entry = JsonMap::new();
    entry.insert("name".to_string(), json!(metric.name));
    entry.insert("sql".to_string(), json!(metric.sql));
    entry.insert("public".to_string(), json!(metric.public));
    if let Some(agg) = &metric.agg {
        if let Some(name) = enum_json_name(agg) {
            entry.insert("agg".to_string(), json!(name));
        }
    }
    if let Some(name) = enum_json_name(&metric.r#type) {
        entry.insert("type".to_string(), json!(name));
    }
    if let Some(label) = &metric.label {
        entry.insert("label".to_string(), json!(label));
    }
    if let Some(format) = &metric.format {
        entry.insert("format".to_string(), json!(format));
    }
    if let Some(value_format_name) = &metric.value_format_name {
        entry.insert("value_format_name".to_string(), json!(value_format_name));
    }
    if let Some(description) = &metric.description {
        entry.insert("description".to_string(), json!(description));
    }
    if let Some(base_metric) = &metric.base_metric {
        entry.insert("base_metric".to_string(), json!(base_metric));
    }
    if !metric.filters.is_empty() {
        entry.insert("filters".to_string(), json!(metric.filters));
    }
    JsonValue::Object(entry)
}

fn relationship_json(
    model: &Model,
    relationship: &Relationship,
    model_map: &HashMap<&str, &Model>,
) -> JsonValue {
    let mut entry = JsonMap::new();
    entry.insert("name".to_string(), json!(relationship.name));
    entry.insert(
        "type".to_string(),
        json!(enum_json_name(&relationship.r#type).unwrap_or_else(|| "many_to_one".to_string())),
    );
    if let Some(foreign_key) = &relationship.foreign_key {
        entry.insert("foreign_key".to_string(), json!(foreign_key));
    }
    if let Some(primary_key) = &relationship.primary_key {
        entry.insert("primary_key".to_string(), json!(primary_key));
    }
    if let Some(through) = &relationship.through {
        entry.insert("through".to_string(), json!(through));
    }
    if let Some(through_fk) = &relationship.through_foreign_key {
        entry.insert("through_foreign_key".to_string(), json!(through_fk));
    }
    if let Some(related_fk) = &relationship.related_foreign_key {
        entry.insert("related_foreign_key".to_string(), json!(related_fk));
    }

    if let Some(join_condition) = format_join_condition(model, relationship, model_map) {
        entry.insert("join_condition".to_string(), json!(join_condition));
    }

    JsonValue::Object(entry)
}

fn format_join_condition(
    model: &Model,
    relationship: &Relationship,
    model_map: &HashMap<&str, &Model>,
) -> Option<String> {
    let related_name = relationship.related_model();
    let related_model = model_map.get(related_name)?;
    let model_name = model.name.as_str();

    match relationship.r#type {
        RelationshipType::Cross => Some("TRUE".to_string()),
        RelationshipType::ManyToOne => {
            let fk = relationship.fk();
            let pk = relationship
                .primary_key
                .clone()
                .unwrap_or_else(|| related_model.primary_key.clone());
            Some(format!("{model_name}.{fk} = {related_name}.{pk}"))
        }
        RelationshipType::OneToMany | RelationshipType::OneToOne => {
            let fk = relationship.foreign_key.clone()?;
            let pk = model.primary_key.clone();
            Some(format!("{related_name}.{fk} = {model_name}.{pk}"))
        }
        RelationshipType::ManyToMany => {
            if let Some(through) = &relationship.through {
                let _junction_model = model_map.get(through.as_str())?;
                let (junction_self_fk, junction_related_fk) = relationship.junction_keys();
                let junction_self_fk = junction_self_fk?;
                let junction_related_fk = junction_related_fk?;
                let base_pk = model.primary_key.clone();
                let related_pk = relationship
                    .primary_key
                    .clone()
                    .unwrap_or_else(|| related_model.primary_key.clone());
                return Some(format!(
                    "{model_name}.{base_pk} = {through}.{junction_self_fk} AND {through}.{junction_related_fk} = {related_name}.{related_pk}"
                ));
            }

            relationship.foreign_key.clone().map(|foreign_key| {
                format!(
                    "{model_name}.{} = {related_name}.{foreign_key}",
                    model.primary_key
                )
            })
        }
    }
}

#[cfg(feature = "runtime-server-adbc")]
fn adbc_value_to_json(value: &AdbcValue) -> JsonValue {
    match value {
        AdbcValue::Null => JsonValue::Null,
        AdbcValue::Bool(v) => json!(v),
        AdbcValue::I64(v) => json!(v),
        AdbcValue::U64(v) => json!(v),
        AdbcValue::F64(v) => json!(v),
        AdbcValue::String(v) => json!(v),
        AdbcValue::Bytes(v) => json!(v),
    }
}

#[tokio::main]
async fn main() -> Result<(), Box<dyn std::error::Error>> {
    let config = parse_config()?;
    let runtime = load_runtime(&config.models_path)?;

    let state = Arc::new(AppState {
        runtime: Arc::new(runtime),
        enforce_visibility: config.enforce_visibility,
        trust_user_header: config.trust_user_header,
        default_user_attributes: config.user_attributes,
        adbc_driver: config.adbc_driver,
        adbc_uri: config.adbc_uri,
        adbc_entrypoint: config.adbc_entrypoint,
        database_options: config.database_options,
        connection_options: config.connection_options,
        #[cfg(feature = "runtime-server-adbc")]
        adbc_semaphore: Arc::new(Semaphore::new(config.max_concurrent_queries)),
        max_concurrent_queries: config.max_concurrent_queries,
        query_timeout_secs: config.query_timeout_secs,
        max_result_rows: config.max_result_rows,
        max_result_bytes: config.max_result_bytes,
    });
    let controls = Arc::new(HttpControls {
        auth_token: config.auth_token,
        cors_origins: config.cors_origins,
        max_request_body_bytes: config.max_request_body_bytes,
        trust_user_header: config.trust_user_header,
    });

    let app = Router::new()
        .route("/readyz", get(readyz))
        .route("/health", get(health))
        // The embedded UI keeps its bearer when session exchange is unsupported.
        .route(
            "/auth/session",
            post(|| async {
                json_error(StatusCode::NOT_FOUND, "Session exchange is not supported")
            }),
        )
        .route("/describe", get(describe))
        .route("/graph", get(graph))
        .route("/models", get(list_models).post(get_models))
        .route("/models/{model}", get(get_model))
        .route("/compile", post(compile_query))
        .route("/query", post(run_query))
        .route("/query/compile", post(compile_query))
        .route("/query/run", post(run_query))
        .route("/sql/compile", post(compile_sql))
        .route("/sql", post(run_sql))
        .route("/raw", post(run_raw_sql))
        .with_state(state)
        .layer(middleware::from_fn_with_state(
            controls,
            http_controls_middleware,
        ))
        // Added after the auth layer so the embedded UI shell stays public.
        .fallback(ui_fallback);

    eprintln!("sqlctx-server listening on {}", config.bind);
    let listener = tokio::net::TcpListener::bind(&config.bind).await?;
    axum::serve(listener, app).await?;
    Ok(())
}

#[cfg(all(test, feature = "runtime-server-adbc"))]
mod arrow_stream_tests {
    use super::*;
    use tokio_stream::StreamExt;

    fn state() -> AppState {
        security_tests::test_state(SqlctxRuntime::from_graph(Default::default()), false)
    }

    #[tokio::test]
    async fn chunks_survive_backpressure_and_final_partial_flush() {
        let response =
            arrow_chunked_response(&state(), Duration::from_secs(5), |ready, chunk, _| {
                ready();
                for index in 0..=ARROW_STREAM_CAPACITY {
                    chunk(vec![index as u8]).unwrap();
                }
                chunk(b"tail".to_vec()).unwrap();
                Ok(0)
            })
            .await
            .unwrap();
        let mut body = response.into_body().into_data_stream();
        for index in 0..=ARROW_STREAM_CAPACITY {
            assert_eq!(&body.next().await.unwrap().unwrap()[..], &[index as u8]);
        }
        assert_eq!(&body.next().await.unwrap().unwrap()[..], b"tail");
        assert!(body.next().await.is_none());
    }

    #[tokio::test]
    async fn failed_or_panicked_producer_never_ends_as_clean_eof() {
        for panic in [false, true] {
            let response =
                arrow_chunked_response(&state(), Duration::from_secs(5), move |ready, chunk, _| {
                    ready();
                    chunk(b"prefix".to_vec()).unwrap();
                    if panic {
                        panic!("private driver details");
                    }
                    Err(sqlctx::SqlctxError::Database(
                        "private driver details".into(),
                    ))
                })
                .await
                .unwrap();
            let mut body = response.into_body().into_data_stream();
            assert_eq!(&body.next().await.unwrap().unwrap()[..], b"prefix");
            let error = body.next().await.unwrap().unwrap_err().to_string();
            assert!(!error.contains("private driver details"));
            if panic {
                assert!(error.contains("terminated unexpectedly"));
            } else {
                assert!(error.contains("execution failed"));
            }
            assert!(body.next().await.is_none());
        }
    }

    #[tokio::test]
    async fn disconnect_stops_partial_writes_before_the_next_flush() {
        let (resume, disconnected) = tokio::sync::oneshot::channel();
        let (done, result) = tokio::sync::oneshot::channel();
        let response =
            arrow_chunked_response(&state(), Duration::from_secs(5), move |ready, chunk, _| {
                ready();
                disconnected.blocking_recv().unwrap();
                done.send(chunk(b"batch".to_vec())).unwrap();
                Ok(0)
            })
            .await
            .unwrap();
        drop(response);
        resume.send(()).unwrap();
        assert!(result.await.unwrap().is_err());
    }

    #[tokio::test]
    async fn disconnect_or_deadline_unblocks_writer_on_full_channel() {
        for disconnect in [true, false] {
            let (full, ready) = tokio::sync::oneshot::channel();
            let (done, result) = tokio::sync::oneshot::channel();
            let timeout = if disconnect {
                Duration::from_secs(5)
            } else {
                Duration::from_millis(500)
            };
            let response = arrow_chunked_response(&state(), timeout, move |ready, chunk, _| {
                ready();
                for _ in 0..ARROW_STREAM_CAPACITY {
                    chunk(vec![1]).unwrap();
                }
                full.send(()).unwrap();
                done.send(chunk(b"blocked".to_vec())).unwrap();
                Ok(0)
            })
            .await
            .unwrap();
            ready.await.unwrap();
            // Do not poll the body while the channel is full.
            let mut response = Some(response);
            if disconnect {
                drop(response.take());
            }
            assert!(tokio::time::timeout(Duration::from_secs(3), result)
                .await
                .unwrap()
                .unwrap()
                .is_err());
            if let Some(response) = response {
                let error = to_bytes(response.into_body(), usize::MAX)
                    .await
                    .unwrap_err();
                assert!(error.to_string().contains("timed out"), "{error}");
            }
        }
    }

    #[tokio::test]
    async fn deadline_interrupts_batch_fetch_after_schema_is_ready() {
        let (handle, observe) = tokio::sync::oneshot::channel();
        let (resume, blocked) = tokio::sync::oneshot::channel();
        let (done, result) = tokio::sync::oneshot::channel();
        let response = arrow_chunked_response(
            &state(),
            Duration::from_millis(500),
            move |ready, chunk, cancel| {
                ready();
                chunk(b"schema".to_vec()).unwrap();
                assert!(handle.send(cancel.clone()).is_ok());
                blocked.blocking_recv().unwrap();
                done.send(chunk(b"late".to_vec())).unwrap();
                Ok(0)
            },
        )
        .await
        .unwrap();
        let cancel = observe.await.unwrap();
        let mut body = response.into_body().into_data_stream();
        assert_eq!(&body.next().await.unwrap().unwrap()[..], b"schema");
        let error = tokio::time::timeout(Duration::from_secs(3), body.next())
            .await
            .unwrap()
            .unwrap()
            .unwrap_err();
        assert!(error.to_string().contains("timed out"), "{error}");
        assert!(body.next().await.is_none());
        tokio::time::timeout(Duration::from_secs(3), async {
            while !cancel.is_cancelled() {
                tokio::task::yield_now().await;
            }
        })
        .await
        .unwrap();
        resume.send(()).unwrap();
        assert!(result.await.unwrap().is_err());
    }
}

#[cfg(test)]
mod security_tests {
    use super::*;

    pub(super) fn test_state(runtime: SqlctxRuntime, enforce_visibility: bool) -> AppState {
        AppState {
            runtime: Arc::new(runtime),
            enforce_visibility,
            trust_user_header: false,
            default_user_attributes: None,
            adbc_driver: None,
            adbc_uri: None,
            adbc_entrypoint: None,
            database_options: vec![],
            connection_options: vec![],
            #[cfg(feature = "runtime-server-adbc")]
            adbc_semaphore: Arc::new(Semaphore::new(DEFAULT_MAX_CONCURRENT_QUERIES)),
            max_concurrent_queries: DEFAULT_MAX_CONCURRENT_QUERIES,
            query_timeout_secs: DEFAULT_QUERY_TIMEOUT_SECS,
            max_result_rows: DEFAULT_MAX_RESULT_ROWS,
            max_result_bytes: DEFAULT_MAX_RESULT_BYTES,
        }
    }

    #[tokio::test]
    async fn execution_formats_reject_non_query_sql_before_driver_access() {
        let state = test_state(SqlctxRuntime::from_graph(Default::default()), false);
        for format in [
            ResponseFormat::Json,
            ResponseFormat::Arrow(ArrowTransport::Buffered),
            ResponseFormat::Arrow(ArrowTransport::Chunked),
        ] {
            for sql in ["DELETE FROM orders", "SELECT 1; DROP TABLE orders"] {
                let error = execute_sql_response(&state, sql.into(), None, "/sql", format)
                    .await
                    .expect_err("non-query execution must fail");
                assert_eq!(error.0, StatusCode::BAD_REQUEST);
                assert!(error.1.error.contains("query statement"));
            }
            let error = execute_sql_response(&state, "SELECT 1".into(), None, "/sql", format)
                .await
                .expect_err("test has no configured ADBC driver");
            assert!(error.1.error.contains("ADBC"));
        }
    }

    #[tokio::test]
    async fn raw_sql_is_forbidden_when_visibility_or_policies_are_active() {
        let state = Arc::new(test_state(
            SqlctxRuntime::from_graph(Default::default()),
            true,
        ));
        let err = run_raw_sql(
            State(state),
            Query(ResponseFormatParams::default()),
            HeaderMap::new(),
            Json(SQLRequest {
                query: "SELECT 1".to_string(),
            }),
        )
        .await
        .expect_err("/raw must be forbidden under enforce_visibility");
        assert_eq!(err.0, StatusCode::FORBIDDEN);
    }

    #[test]
    fn bearer_compare_is_case_insensitive_on_scheme_and_exact_on_token() {
        assert!(bearer_token_matches("Bearer secret123", "secret123"));
        assert!(bearer_token_matches("bearer secret123", "secret123"));
        assert!(!bearer_token_matches("Bearer secret124", "secret123"));
        assert!(!bearer_token_matches("Basic secret123", "secret123"));
        assert!(!bearer_token_matches("secret123", "secret123"));
    }

    #[test]
    fn cors_wildcard_emits_star_and_explicit_emits_vary_origin() {
        let wildcard = HttpControls {
            auth_token: None,
            cors_origins: vec!["*".into()],
            max_request_body_bytes: 1024,
            trust_user_header: false,
        };
        let req = Request::builder()
            .header(header::ORIGIN, "https://evil.example")
            .body(Body::empty())
            .unwrap();
        let matched = cors_allowed_origin(&wildcard, &req).unwrap();
        assert_eq!(matched.origin, "*");
        assert!(!matched.vary_origin);

        let explicit = HttpControls {
            auth_token: None,
            cors_origins: vec!["https://app.example".into()],
            max_request_body_bytes: 1024,
            trust_user_header: false,
        };
        let req = Request::builder()
            .header(header::ORIGIN, "https://app.example")
            .body(Body::empty())
            .unwrap();
        let matched = cors_allowed_origin(&explicit, &req).unwrap();
        assert_eq!(matched.origin, "https://app.example");
        assert!(matched.vary_origin);
        let resp = apply_cors(StatusCode::OK.into_response(), Some(matched));
        assert_eq!(resp.headers().get(header::VARY).unwrap(), "Origin");
    }

    #[test]
    fn validate_server_filter_and_semicolon_detection_harden_sql() {
        assert!(validate_server_filter("orders.status = 'active'").is_ok());
        assert!(validate_server_filter("1=1; DROP TABLE orders").is_err());
        assert!(validate_server_filter("1=1 UNION SELECT secret FROM users").is_err());
        assert!(validate_server_filter("1=1 ORDER BY 1").is_err());
        assert!(validate_server_filter("id IN (SELECT id FROM secret)").is_err());
        assert!(!has_unquoted_semicolon("SELECT 'a;b'"));
        assert!(!has_unquoted_semicolon("SELECT 1 -- ; comment"));
        assert!(has_unquoted_semicolon("SELECT 'a\\''; DROP TABLE x"));
        assert!(serde_json::from_str::<QueryRequest>(r#"{"unknown_field": 1}"#).is_err());
    }

    #[tokio::test]
    async fn ui_fallback_rejects_post_and_missing_assets() {
        let post_req = Request::builder()
            .method(Method::POST)
            .uri("/unknown")
            .body(Body::empty())
            .unwrap();
        assert_eq!(
            ui_fallback(post_req).await.status(),
            StatusCode::METHOD_NOT_ALLOWED
        );

        let missing_asset = Request::builder()
            .method(Method::GET)
            .uri("/assets/nonexistent.js")
            .body(Body::empty())
            .unwrap();
        assert_eq!(
            ui_fallback(missing_asset).await.status(),
            StatusCode::NOT_FOUND
        );
    }

    #[test]
    fn debug_redacts_secrets() {
        let controls = HttpControls {
            auth_token: Some("super-secret-token".into()),
            cors_origins: vec![],
            max_request_body_bytes: 1024,
            trust_user_header: false,
        };
        let rendered = format!("{controls:?}");
        assert!(!rendered.contains("super-secret-token"));
        assert!(rendered.contains("<redacted>"));
    }
}

#[cfg(test)]
mod metadata_tests {
    use super::*;

    #[test]
    fn metric_metadata_preserves_explicit_and_named_formats() {
        let mut metric = Metric::new("aov");
        assert!(metric_json(&metric).get("value_format_name").is_none());
        metric.value_format_name = Some("usd".into());
        let named = metric_json(&metric);
        assert_eq!(named["value_format_name"], "usd");
        assert!(named.get("format").is_none());
        metric.format = Some("#,##0.00".into());
        let explicit = metric_json(&metric);
        assert_eq!(explicit["format"], "#,##0.00");
        assert_eq!(explicit["value_format_name"], "usd");
    }
}
