//! Axum handlers for direct Rust-path LLM proxying and transparent Python fallback.

use std::sync::Arc;

use axum::body::{to_bytes, Body};
use axum::extract::{Request, State};
use axum::response::{IntoResponse, Response};
use axum::Json;
use bytes::Bytes;
use chrono::{SecondsFormat, Utc};
use futures_util::stream;
use futures_util::StreamExt;
use http::header::{HeaderName, HeaderValue, CONTENT_LENGTH, CONTENT_TYPE, RETRY_AFTER};
use http::{HeaderMap, StatusCode, Uri};
use redis::aio::ConnectionManager;
use serde_json::{json, Value};
use tokio::sync::RwLock;
use tracing::{debug, warn};

use crate::auth::{self, AuthDecision};
use crate::config::Config;
use crate::ratelimit::{RateLimitDecision, RateLimiter};
use crate::routing::{self, RouteDecision};
use crate::snapshot::{SnapshotState, STREAM_USAGE};

const HEADER_DATA_PLANE: &str = "x-gateway-data-plane";
const DP_RUST: &str = "rust";
const DP_PYTHON_FALLBACK: &str = "python-fallback";
const MAX_JSON_USAGE_INSPECT_BYTES: usize = 4 * 1024 * 1024;
const MAX_SSE_LINE_BUFFER_BYTES: usize = 64 * 1024;

#[derive(Clone)]
pub struct AppState {
    pub config: Arc<Config>,
    pub snapshot: SnapshotState,
    pub redis: Arc<RwLock<Option<ConnectionManager>>>,
    pub rate_limiter: RateLimiter,
    pub http_client: reqwest::Client,
}

#[derive(Debug, Default, Clone)]
struct UsageCounts {
    input_tokens: u64,
    output_tokens: u64,
    cached_tokens: u64,
}

#[derive(Debug, Clone)]
struct UsageEvent {
    owner_id: String,
    api_key_hash: String,
    model: String,
    provider: String,
    usage: UsageCounts,
    status: u16,
}

/// Health endpoint for the standalone data-plane proxy container.
pub async fn dp_health(State(state): State<AppState>) -> impl IntoResponse {
    let snap = state.snapshot.get().await;
    let snapshot_version = snap.meta.as_ref().map(|m| m.version).unwrap_or(0);
    let key_count = snap.keys.len();
    let route_count = snap.routes.len();
    let rust_eligible_routes = snap.rust_eligible_routes();
    let rust_proxy_enabled = snap.policies.rust_proxy_enabled;

    Json(json!({
        "status": "ok",
        "snapshot_loaded": snap.loaded,
        "snapshot_version": snapshot_version,
        "key_count": key_count,
        "route_count": route_count,
        "rust_eligible_routes": rust_eligible_routes,
        "rust_proxy_enabled": rust_proxy_enabled,
    }))
}

/// Inference handler for `POST /v1/chat/completions`, `POST /v1/completions`,
/// `POST /v1/embeddings`, and `GET /v1/models`.
pub async fn inference_handler(State(state): State<AppState>, req: Request) -> Response {
    let (parts, body) = req.into_parts();
    let path = parts.uri.path().to_string();
    let method = parts.method.clone();
    let headers = parts.headers.clone();
    let uri = parts.uri.clone();

    let snap = state.snapshot.get().await;
    let max_bytes = snap.policies.max_request_bytes;

    // 1. Enforce max_request_bytes before buffering/proxying inference POST bodies.
    if method == http::Method::POST {
        if let Some(cl) = content_length(&headers) {
            if cl > max_bytes {
                return json_error(
                    StatusCode::PAYLOAD_TOO_LARGE,
                    "Request body exceeds maximum allowed size",
                    "request_too_large",
                );
            }
        }
    }

    // 2. Fast policy check before reading/charging RPM so Python-only traffic
    //    never gets double-counted or blocked on the Rust path.
    if let Some(reason) = routing::policy_fallback_reason(&snap.policies, snap.loaded, &path) {
        debug!(path = %path, reason, "falling back to Python upstream before auth");
        return forward_to_python_streaming(&state, method, &uri, &headers, body).await;
    }

    let body_bytes = if method == http::Method::POST {
        match to_bytes(body, max_bytes).await {
            Ok(b) => b,
            Err(_) => {
                return json_error(
                    StatusCode::PAYLOAD_TOO_LARGE,
                    "Request body exceeds maximum allowed size",
                    "request_too_large",
                );
            }
        }
    } else {
        Bytes::new()
    };

    // 3. Authenticate against `gw:dp:keys`.
    let (key_record, key_hash) = match auth::authenticate(&headers, &snap, &path) {
        AuthDecision::Allow(rec, hash) => (rec, hash),
        AuthDecision::FallbackToPython(reason) => {
            debug!(path = %path, reason, "auth fell back to Python upstream");
            return forward_to_python_bytes(&state, method, &uri, &headers, body_bytes).await;
        }
        AuthDecision::Unauthorized(reason) => {
            let status = if reason == "insufficient_scope" {
                StatusCode::FORBIDDEN
            } else {
                StatusCode::UNAUTHORIZED
            };
            return json_error(status, reason, "authentication_error");
        }
    };

    // 4. Parse `model` for POST inference requests (invalid JSON falls back to
    //    Python so FastAPI emits its canonical 422 response).
    let model: Option<String> = if method == http::Method::POST && !body_bytes.is_empty() {
        match serde_json::from_slice::<Value>(&body_bytes) {
            Ok(val) => val
                .get("model")
                .and_then(|v| v.as_str())
                .map(|s| s.trim().to_string())
                .filter(|s| !s.is_empty()),
            Err(_) => {
                debug!(path = %path, "non-JSON inference body; falling back to Python");
                return forward_to_python_bytes(&state, method, &uri, &headers, body_bytes).await;
            }
        }
    } else {
        None
    };

    // 5. Select a Rust-eligible route via weighted BLAKE2b rendezvous hashing.
    let session_hint = headers
        .get("x-llm-gateway-session-id")
        .or_else(|| headers.get("x-llm-gateway-run-id"))
        .and_then(|v| v.to_str().ok())
        .map(str::trim)
        .filter(|s| !s.is_empty());

    let routing_key = match session_hint {
        Some(sess) => format!("{}|s={sess}|m={}", key_record.owner_id, model.as_deref().unwrap_or("")),
        None => format!("{}|m={}", key_record.owner_id, model.as_deref().unwrap_or("")),
    };

    let route = match routing::select_route(&snap, &path, model.as_deref(), &routing_key) {
        RouteDecision::Rust(r) => r,
        RouteDecision::PythonFallback(reason) => {
            debug!(path = %path, reason, "routing fell back to Python upstream");
            return forward_to_python_bytes(&state, method, &uri, &headers, body_bytes).await;
        }
    };

    // 6. Enforce per-key RPM limit in Redis.
    let redis_conn = state.redis.read().await.clone();
    let rpm_limit = key_record
        .rate_limit_rpm
        .unwrap_or(snap.policies.default_rate_limit_rpm);
    match state
        .rate_limiter
        .check(redis_conn.as_ref(), &key_hash, rpm_limit)
        .await
    {
        RateLimitDecision::Allowed { .. } => {}
        RateLimitDecision::Limited { retry_after_s } => {
            let mut resp = json_error(
                StatusCode::TOO_MANY_REQUESTS,
                "Rate limit exceeded",
                "rate_limit_error",
            );
            if let Ok(val) = HeaderValue::from_str(&retry_after_s.to_string()) {
                resp.headers_mut().insert(RETRY_AFTER, val);
            }
            return resp;
        }
    }

    // 7. Forward directly to the selected Rust-eligible backend (with fallback URLs).
    let mut candidate_bases = Vec::with_capacity(1 + route.fallback_urls.len());
    candidate_bases.push(route.base_url.trim_end_matches('/').to_string());
    for fb in &route.fallback_urls {
        let trimmed = fb.trim().trim_end_matches('/');
        if !trimmed.is_empty() {
            candidate_bases.push(trimmed.to_string());
        }
    }

    let path_and_query = uri
        .path_and_query()
        .map(|pq| pq.as_str())
        .unwrap_or(path.as_str());

    let mut last_err: Option<reqwest::Error> = None;
    let mut upstream_resp: Option<reqwest::Response> = None;
    for base in &candidate_bases {
        let target_url = format!("{base}{path_and_query}");
        let mut out_req = state.http_client.request(method.clone(), &target_url);
        out_req = apply_request_headers(out_req, &headers, true);
        if !body_bytes.is_empty() {
            out_req = out_req.body(body_bytes.clone());
        }

        match out_req.send().await {
            Ok(resp) => {
                upstream_resp = Some(resp);
                break;
            }
            Err(err) => {
                warn!(url = %target_url, error = %err, "upstream request failed");
                last_err = Some(err);
            }
        }
    }

    let upstream_resp = match upstream_resp {
        Some(r) => r,
        None => {
            if snap.policies.fallback_to_python {
                warn!(
                    route = %route.name,
                    error = ?last_err,
                    "all Rust backend URLs failed; falling back to Python upstream"
                );
                return forward_to_python_bytes(&state, method, &uri, &headers, body_bytes).await;
            }
            return json_error(
                StatusCode::BAD_GATEWAY,
                "Upstream backend unavailable",
                "upstream_error",
            );
        }
    };

    let status = StatusCode::from_u16(upstream_resp.status().as_u16())
        .unwrap_or(StatusCode::BAD_GATEWAY);
    let resp_headers = upstream_resp.headers().clone();
    let content_type_val = resp_headers
        .get(CONTENT_TYPE)
        .and_then(|v| v.to_str().ok())
        .unwrap_or("")
        .to_ascii_lowercase();
    let is_sse = content_type_val.contains("text/event-stream");
    let provider = if route.backend_type.is_empty() {
        route.name.clone()
    } else {
        route.backend_type.clone()
    };
    let model_label = model.unwrap_or_default();

    if is_sse {
        let guard = UsageEmitGuard {
            redis: redis_conn.clone(),
            maxlen: state.config.usage_stream_maxlen,
            event: UsageEvent {
                owner_id: key_record.owner_id,
                api_key_hash: key_hash,
                model: model_label,
                provider,
                usage: UsageCounts::default(),
                status: status.as_u16(),
            },
            tracker: SseUsageTracker::default(),
            emitted: false,
        };

        let byte_stream = upstream_resp.bytes_stream();
        let tracked = stream::unfold((byte_stream, guard), |(mut s, mut g)| async move {
            match s.next().await {
                Some(Ok(chunk)) => {
                    g.tracker.feed(&chunk);
                    Some((Ok::<Bytes, reqwest::Error>(chunk), (s, g)))
                }
                Some(Err(err)) => {
                    g.emit();
                    Some((Err(err), (s, g)))
                }
                None => {
                    g.emit();
                    None
                }
            }
        });

        let mut builder = Response::builder().status(status);
        copy_response_headers(builder.headers_mut(), &resp_headers, DP_RUST, true);
        return builder
            .body(Body::from_stream(tracked))
            .unwrap_or_else(|_| StatusCode::INTERNAL_SERVER_ERROR.into_response());
    }

    let is_json = content_type_val.contains("application/json");
    let resp_len = content_length(&resp_headers);
    if is_json && matches!(resp_len, Some(len) if len <= MAX_JSON_USAGE_INSPECT_BYTES) {
        match upstream_resp.bytes().await {
            Ok(bytes) => {
                let usage = extract_usage_from_json_bytes(&bytes).unwrap_or_default();
                spawn_usage_emit(
                    redis_conn.clone(),
                    state.config.usage_stream_maxlen,
                    UsageEvent {
                        owner_id: key_record.owner_id,
                        api_key_hash: key_hash,
                        model: model_label,
                        provider,
                        usage,
                        status: status.as_u16(),
                    },
                );
                let mut builder = Response::builder().status(status);
                copy_response_headers(builder.headers_mut(), &resp_headers, DP_RUST, false);
                return builder
                    .body(Body::from(bytes))
                    .unwrap_or_else(|_| StatusCode::INTERNAL_SERVER_ERROR.into_response());
            }
            Err(err) => {
                warn!(error = %err, "failed reading upstream JSON response body");
                return json_error(
                    StatusCode::BAD_GATEWAY,
                    "Failed reading upstream response",
                    "upstream_error",
                );
            }
        }
    }

    // Large or non-JSON non-SSE response: stream through without buffering.
    spawn_usage_emit(
        redis_conn,
        state.config.usage_stream_maxlen,
        UsageEvent {
            owner_id: key_record.owner_id,
            api_key_hash: key_hash,
            model: model_label,
            provider,
            usage: UsageCounts::default(),
            status: status.as_u16(),
        },
    );
    let mut builder = Response::builder().status(status);
    copy_response_headers(builder.headers_mut(), &resp_headers, DP_RUST, true);
    builder
        .body(Body::from_stream(upstream_resp.bytes_stream()))
        .unwrap_or_else(|_| StatusCode::INTERNAL_SERVER_ERROR.into_response())
}

/// Catch-all handler transparently forwarding all other routes to Python.
pub async fn python_fallback_handler(State(state): State<AppState>, req: Request) -> Response {
    let (parts, body) = req.into_parts();
    forward_to_python_streaming(&state, parts.method, &parts.uri, &parts.headers, body).await
}

async fn forward_to_python_streaming(
    state: &AppState,
    method: http::Method,
    uri: &Uri,
    headers: &HeaderMap,
    body: Body,
) -> Response {
    let path_and_query = uri.path_and_query().map(|pq| pq.as_str()).unwrap_or("/");
    let target_url = format!("{}{path_and_query}", state.config.python_upstream_url);

    let mut out_req = state.http_client.request(method, &target_url);
    out_req = apply_request_headers(out_req, headers, false);
    out_req = out_req.body(reqwest::Body::wrap_stream(body.into_data_stream()));

    send_python_proxy_response(out_req, &target_url).await
}

async fn forward_to_python_bytes(
    state: &AppState,
    method: http::Method,
    uri: &Uri,
    headers: &HeaderMap,
    body: Bytes,
) -> Response {
    let path_and_query = uri.path_and_query().map(|pq| pq.as_str()).unwrap_or("/");
    let target_url = format!("{}{path_and_query}", state.config.python_upstream_url);

    let mut out_req = state.http_client.request(method, &target_url);
    out_req = apply_request_headers(out_req, headers, false);
    if !body.is_empty() {
        out_req = out_req.body(body);
    }

    send_python_proxy_response(out_req, &target_url).await
}

async fn send_python_proxy_response(out_req: reqwest::RequestBuilder, target_url: &str) -> Response {
    let resp = match out_req.send().await {
        Ok(r) => r,
        Err(err) => {
            warn!(url = %target_url, error = %err, "Python upstream request failed");
            return json_error(
                StatusCode::BAD_GATEWAY,
                "Python control-plane upstream unavailable",
                "upstream_error",
            );
        }
    };

    let status = StatusCode::from_u16(resp.status().as_u16()).unwrap_or(StatusCode::BAD_GATEWAY);
    let resp_headers = resp.headers().clone();
    let mut builder = Response::builder().status(status);
    copy_response_headers(builder.headers_mut(), &resp_headers, DP_PYTHON_FALLBACK, true);
    builder
        .body(Body::from_stream(resp.bytes_stream()))
        .unwrap_or_else(|_| StatusCode::INTERNAL_SERVER_ERROR.into_response())
}

fn apply_request_headers(
    mut builder: reqwest::RequestBuilder,
    headers: &HeaderMap,
    strip_auth: bool,
) -> reqwest::RequestBuilder {
    let connection_tokens = connection_header_tokens(headers);
    for (name, value) in headers {
        let lower = name.as_str();
        if is_hop_by_hop(lower)
            || lower == "host"
            || lower == "content-length"
            || (strip_auth && matches!(lower, "authorization" | "x-api-key" | "cookie"))
            || connection_tokens.iter().any(|t| t == lower)
        {
            continue;
        }
        builder = builder.header(name, value);
    }
    builder
}

fn copy_response_headers(
    target: Option<&mut HeaderMap>,
    source: &HeaderMap,
    data_plane: &'static str,
    strip_content_length: bool,
) {
    let Some(target) = target else {
        return;
    };
    let connection_tokens = connection_header_tokens(source);
    for (name, value) in source {
        let lower = name.as_str();
        if is_hop_by_hop(lower)
            || (strip_content_length && lower == "content-length")
            || connection_tokens.iter().any(|t| t == lower)
        {
            continue;
        }
        target.append(name.clone(), value.clone());
    }
    target.insert(
        HeaderName::from_static(HEADER_DATA_PLANE),
        HeaderValue::from_static(data_plane),
    );
}

fn is_hop_by_hop(lower_name: &str) -> bool {
    matches!(
        lower_name,
        "connection"
            | "keep-alive"
            | "proxy-authenticate"
            | "proxy-authorization"
            | "te"
            | "trailers"
            | "transfer-encoding"
            | "upgrade"
    )
}

fn connection_header_tokens(headers: &HeaderMap) -> Vec<String> {
    headers
        .get_all(http::header::CONNECTION)
        .iter()
        .filter_map(|v| v.to_str().ok())
        .flat_map(|s| s.split(','))
        .map(|t| t.trim().to_ascii_lowercase())
        .filter(|t| !t.is_empty())
        .collect()
}

fn content_length(headers: &HeaderMap) -> Option<usize> {
    headers
        .get(CONTENT_LENGTH)
        .and_then(|v| v.to_str().ok())
        .and_then(|s| s.trim().parse::<usize>().ok())
}

fn json_error(status: StatusCode, message: &str, err_type: &str) -> Response {
    (
        status,
        Json(json!({
            "error": {
                "message": message,
                "type": err_type,
            }
        })),
    )
        .into_response()
}

/// Incremental SSE `data:` line scanner that tracks only the latest `usage`
/// object with O(1) bounded memory (never buffers the full response stream).
#[derive(Debug, Default)]
struct SseUsageTracker {
    line_buf: Vec<u8>,
    overflowing: bool,
    latest_usage: Option<UsageCounts>,
}

impl SseUsageTracker {
    fn feed(&mut self, chunk: &[u8]) {
        for &b in chunk {
            if b == b'\n' || b == b'\r' {
                if !self.overflowing && !self.line_buf.is_empty() {
                    self.process_line();
                }
                self.line_buf.clear();
                self.overflowing = false;
            } else if !self.overflowing {
                if self.line_buf.len() < MAX_SSE_LINE_BUFFER_BYTES {
                    self.line_buf.push(b);
                } else {
                    self.overflowing = true;
                }
            }
        }
    }

    fn finish(&mut self) {
        if !self.overflowing && !self.line_buf.is_empty() {
            self.process_line();
        }
        self.line_buf.clear();
        self.overflowing = false;
    }

    fn process_line(&mut self) {
        let Some(rest) = self.line_buf.strip_prefix(b"data:") else {
            return;
        };
        let payload = rest.strip_prefix(b" ").unwrap_or(rest);
        if payload.is_empty() || payload == b"[DONE]" {
            return;
        }
        // Quick byte pre-check to avoid JSON parsing chunks without usage.
        if !payload.windows(7).any(|w| w == b"\"usage\"") {
            return;
        }
        if let Some(usage) = extract_usage_from_json_bytes(payload) {
            self.latest_usage = Some(usage);
        }
    }
}

struct UsageEmitGuard {
    redis: Option<ConnectionManager>,
    maxlen: usize,
    event: UsageEvent,
    tracker: SseUsageTracker,
    emitted: bool,
}

impl UsageEmitGuard {
    fn emit(&mut self) {
        if self.emitted {
            return;
        }
        self.emitted = true;
        self.tracker.finish();
        if let Some(usage) = self.tracker.latest_usage.take() {
            self.event.usage = usage;
        }
        spawn_usage_emit(self.redis.clone(), self.maxlen, self.event.clone());
    }
}

impl Drop for UsageEmitGuard {
    fn drop(&mut self) {
        self.emit();
    }
}

fn extract_usage_from_json_bytes(bytes: &[u8]) -> Option<UsageCounts> {
    let val: Value = serde_json::from_slice(bytes).ok()?;
    let usage = val.get("usage")?.as_object()?;
    let input_tokens = usage
        .get("prompt_tokens")
        .or_else(|| usage.get("input_tokens"))
        .and_then(|v| v.as_u64())
        .unwrap_or(0);
    let output_tokens = usage
        .get("completion_tokens")
        .or_else(|| usage.get("output_tokens"))
        .and_then(|v| v.as_u64())
        .unwrap_or(0);
    let cached_tokens = usage
        .get("prompt_tokens_details")
        .and_then(|d| d.get("cached_tokens"))
        .or_else(|| usage.get("cached_tokens"))
        .and_then(|v| v.as_u64())
        .unwrap_or(0);

    Some(UsageCounts {
        input_tokens,
        output_tokens,
        cached_tokens,
    })
}

fn spawn_usage_emit(redis: Option<ConnectionManager>, maxlen: usize, event: UsageEvent) {
    let Some(mut conn) = redis else {
        return;
    };
    let Ok(handle) = tokio::runtime::Handle::try_current() else {
        return;
    };
    handle.spawn(async move {
        let ts = Utc::now().to_rfc3339_opts(SecondsFormat::Secs, true);
        let res: Result<redis::Value, redis::RedisError> = redis::cmd("XADD")
            .arg(STREAM_USAGE)
            .arg("MAXLEN")
            .arg("~")
            .arg(maxlen)
            .arg("*")
            .arg("owner_id")
            .arg(&event.owner_id)
            .arg("api_key_hash")
            .arg(&event.api_key_hash)
            .arg("model")
            .arg(&event.model)
            .arg("provider")
            .arg(&event.provider)
            .arg("input_tokens")
            .arg(event.usage.input_tokens)
            .arg("output_tokens")
            .arg(event.usage.output_tokens)
            .arg("cached_tokens")
            .arg(event.usage.cached_tokens)
            .arg("status")
            .arg(event.status)
            .arg("ts")
            .arg(&ts)
            .query_async(&mut conn)
            .await;
        if let Err(err) = res {
            warn!(error = %err, stream = STREAM_USAGE, "failed emitting usage event");
        }
    });
}
