//! Redis snapshot synchronization matching `llm_gateway.services.dataplane_sync`.
//!
//! Shared Redis contract:
//! - `gw:dp:meta` (JSON object)
//! - `gw:dp:keys` (JSON object keyed by lowercase hex SHA-256 `key_hash`)
//! - `gw:dp:routes` (JSON array)
//! - `gw:dp:policies` (JSON object)
//! - pub/sub channel `gw:dp:invalidate` (JSON invalidation notification)

use std::collections::HashMap;
use std::sync::Arc;
use std::time::Duration;

use futures_util::StreamExt;
use redis::aio::ConnectionManager;
use redis::AsyncCommands;
use serde::Deserialize;
use tokio::sync::RwLock;
use tracing::{debug, info, warn};

pub const KEY_META: &str = "gw:dp:meta";
pub const KEY_KEYS: &str = "gw:dp:keys";
pub const KEY_ROUTES: &str = "gw:dp:routes";
pub const KEY_POLICIES: &str = "gw:dp:policies";
pub const CHANNEL_INVALIDATE: &str = "gw:dp:invalidate";
pub const STREAM_USAGE: &str = "gw:dp:usage";

fn default_true() -> bool {
    true
}

fn default_weight() -> u64 {
    100
}

fn default_max_request_bytes() -> usize {
    8 * 1024 * 1024
}

fn default_rate_limit_rpm() -> u64 {
    0
}

fn default_schema_version() -> u32 {
    1
}

#[allow(dead_code)]
#[derive(Debug, Clone, Deserialize)]
pub struct SnapshotMeta {
    #[serde(default = "default_schema_version")]
    pub schema_version: u32,
    #[serde(default)]
    pub version: u64,
    #[serde(default)]
    pub published_at: String,
    #[serde(default)]
    pub key_count: usize,
    #[serde(default)]
    pub route_count: usize,
    #[serde(default)]
    pub rust_eligible_routes: usize,
}

#[allow(dead_code)]
#[derive(Debug, Clone, Deserialize)]
pub struct KeyRecord {
    pub owner_id: String,
    #[serde(default)]
    pub scopes: Vec<String>,
    #[serde(default)]
    pub rate_limit_rpm: Option<u64>,
    #[serde(default)]
    pub rate_limit_tpm: Option<u64>,
    #[serde(default)]
    pub max_concurrency: Option<u64>,
    #[serde(default = "default_true")]
    pub is_active: bool,
    #[serde(default)]
    pub expires_at: Option<String>,
}

#[allow(dead_code)]
#[derive(Debug, Clone, Deserialize)]
pub struct RouteRecord {
    pub name: String,
    pub base_url: String,
    #[serde(default)]
    pub backend_type: String,
    #[serde(default)]
    pub models: Vec<String>,
    #[serde(default = "default_weight")]
    pub weight: u64,
    #[serde(default)]
    pub allowed_endpoints: Vec<String>,
    #[serde(default)]
    pub fallback_urls: Vec<String>,
    #[serde(default)]
    pub requires_python: bool,
    #[serde(default)]
    pub reason: Option<String>,
}

#[allow(dead_code)]
#[derive(Debug, Clone, Deserialize)]
pub struct Policies {
    #[serde(default = "default_schema_version")]
    pub schema_version: u32,
    #[serde(default = "default_max_request_bytes")]
    pub max_request_bytes: usize,
    #[serde(default)]
    pub rust_proxy_enabled: bool,
    #[serde(default = "default_true")]
    pub fallback_to_python: bool,
    #[serde(default)]
    pub passthrough_prefixes: Vec<String>,
    #[serde(default = "default_rate_limit_rpm")]
    pub default_rate_limit_rpm: u64,
    #[serde(default = "default_true")]
    pub guardrails_enabled: bool,
}

impl Default for Policies {
    fn default() -> Self {
        Self {
            schema_version: 1,
            max_request_bytes: default_max_request_bytes(),
            rust_proxy_enabled: false,
            fallback_to_python: true,
            passthrough_prefixes: Vec::new(),
            default_rate_limit_rpm: 0,
            guardrails_enabled: true,
        }
    }
}

#[derive(Debug, Clone, Deserialize)]
struct InvalidateMessage {
    #[serde(default)]
    version: u64,
    #[serde(default)]
    reason: String,
    #[serde(default)]
    published_at: String,
}

#[derive(Debug, Default)]
pub struct Snapshot {
    pub loaded: bool,
    pub meta: Option<SnapshotMeta>,
    pub keys: HashMap<String, KeyRecord>,
    pub routes: Vec<RouteRecord>,
    pub policies: Policies,
}

impl Snapshot {
    pub fn rust_eligible_routes(&self) -> usize {
        self.routes.iter().filter(|r| !r.requires_python).count()
    }
}

#[derive(Clone)]
pub struct SnapshotState {
    inner: Arc<RwLock<Arc<Snapshot>>>,
}

impl SnapshotState {
    pub fn new() -> Self {
        Self {
            inner: Arc::new(RwLock::new(Arc::new(Snapshot::default()))),
        }
    }

    /// Return a cheap `Arc` handle to the latest immutable snapshot without
    /// holding any lock across request I/O.
    pub async fn get(&self) -> Arc<Snapshot> {
        let guard = self.inner.read().await;
        Arc::clone(&guard)
    }

    /// Load `gw:dp:meta|keys|routes|policies` from Redis and atomically swap the
    /// active snapshot if all four keys are present and valid JSON.
    pub async fn refresh_from_redis(&self, conn: &mut ConnectionManager) -> Result<bool, String> {
        let meta_raw: Option<String> = conn
            .get(KEY_META)
            .await
            .map_err(|e| format!("redis GET {KEY_META} failed: {e}"))?;
        let keys_raw: Option<String> = conn
            .get(KEY_KEYS)
            .await
            .map_err(|e| format!("redis GET {KEY_KEYS} failed: {e}"))?;
        let routes_raw: Option<String> = conn
            .get(KEY_ROUTES)
            .await
            .map_err(|e| format!("redis GET {KEY_ROUTES} failed: {e}"))?;
        let policies_raw: Option<String> = conn
            .get(KEY_POLICIES)
            .await
            .map_err(|e| format!("redis GET {KEY_POLICIES} failed: {e}"))?;

        let (meta_s, keys_s, routes_s, policies_s) =
            match (meta_raw, keys_raw, routes_raw, policies_raw) {
                (Some(m), Some(k), Some(r), Some(p)) => (m, k, r, p),
                _ => {
                    debug!("data-plane snapshot not yet populated in Redis; keeping current state");
                    return Ok(false);
                }
            };

        let meta: SnapshotMeta =
            serde_json::from_str(&meta_s).map_err(|e| format!("invalid {KEY_META} JSON: {e}"))?;
        let keys: HashMap<String, KeyRecord> =
            serde_json::from_str(&keys_s).map_err(|e| format!("invalid {KEY_KEYS} JSON: {e}"))?;
        let routes: Vec<RouteRecord> = serde_json::from_str(&routes_s)
            .map_err(|e| format!("invalid {KEY_ROUTES} JSON: {e}"))?;
        let policies: Policies = serde_json::from_str(&policies_s)
            .map_err(|e| format!("invalid {KEY_POLICIES} JSON: {e}"))?;

        let version = meta.version;
        let key_count = keys.len();
        let route_count = routes.len();
        let eligible = routes.iter().filter(|r| !r.requires_python).count();
        let enabled = policies.rust_proxy_enabled;

        let new_snapshot = Arc::new(Snapshot {
            loaded: true,
            meta: Some(meta),
            keys,
            routes,
            policies,
        });

        {
            let mut guard = self.inner.write().await;
            *guard = new_snapshot;
        }

        info!(
            version,
            key_count,
            route_count,
            rust_eligible_routes = eligible,
            rust_proxy_enabled = enabled,
            "loaded data-plane snapshot from Redis"
        );
        Ok(true)
    }
}

/// Spawn periodic snapshot refresh task as a fallback behind pub/sub invalidation.
pub fn spawn_refresh_task(
    state: SnapshotState,
    mut conn: ConnectionManager,
    interval_s: u64,
) {
    tokio::spawn(async move {
        let mut ticker = tokio::time::interval(Duration::from_secs(interval_s.max(1)));
        // Skip immediate tick because startup attempts an initial refresh.
        ticker.tick().await;
        loop {
            ticker.tick().await;
            if let Err(err) = state.refresh_from_redis(&mut conn).await {
                warn!(error = %err, "periodic data-plane snapshot refresh failed");
            }
        }
    });
}

/// Spawn Redis pub/sub listener on `gw:dp:invalidate` to trigger immediate refreshes.
pub fn spawn_invalidation_listener(
    state: SnapshotState,
    client: redis::Client,
    mut conn: ConnectionManager,
) {
    tokio::spawn(async move {
        let mut backoff_s = 1u64;
        loop {
            match client.get_async_pubsub().await {
                Ok(mut pubsub) => {
                    if let Err(err) = pubsub.subscribe(CHANNEL_INVALIDATE).await {
                        warn!(error = %err, channel = CHANNEL_INVALIDATE, "failed to subscribe");
                        tokio::time::sleep(Duration::from_secs(backoff_s)).await;
                        backoff_s = (backoff_s * 2).min(30);
                        continue;
                    }
                    info!(channel = CHANNEL_INVALIDATE, "subscribed to snapshot invalidations");
                    backoff_s = 1;

                    let mut messages = pubsub.on_message();
                    while let Some(msg) = messages.next().await {
                        let payload: String = msg.get_payload().unwrap_or_default();
                        if let Ok(inv) = serde_json::from_str::<InvalidateMessage>(&payload) {
                            debug!(
                                version = inv.version,
                                reason = %inv.reason,
                                published_at = %inv.published_at,
                                "received snapshot invalidation"
                            );
                        } else {
                            debug!(payload = %payload, "received snapshot invalidation");
                        }
                        if let Err(err) = state.refresh_from_redis(&mut conn).await {
                            warn!(error = %err, "invalidation-triggered snapshot refresh failed");
                        }
                    }
                    warn!(channel = CHANNEL_INVALIDATE, "pub/sub stream ended; reconnecting");
                }
                Err(err) => {
                    warn!(error = %err, "failed to open Redis pub/sub connection; retrying");
                    tokio::time::sleep(Duration::from_secs(backoff_s)).await;
                    backoff_s = (backoff_s * 2).min(30);
                }
            }
        }
    });
}
