//! Standalone Axum data-plane proxy for LLM Secure Gateway (Phase 3).

mod auth;
mod config;
mod proxy;
mod ratelimit;
mod routing;
mod snapshot;

use std::sync::Arc;
use std::time::Duration;

use axum::routing::{get, post};
use axum::Router;
use redis::aio::ConnectionManager;
use tokio::net::TcpListener;
use tokio::sync::RwLock;
use tracing::{info, warn};

use crate::config::Config;
use crate::proxy::AppState;
use crate::ratelimit::RateLimiter;
use crate::snapshot::SnapshotState;

#[tokio::main]
async fn main() {
    tracing_subscriber::fmt()
        .with_env_filter(
            tracing_subscriber::EnvFilter::try_from_default_env()
                .unwrap_or_else(|_| tracing_subscriber::EnvFilter::new("info")),
        )
        .init();

    let cfg = Arc::new(Config::from_env());
    let snapshot_state = SnapshotState::new();

    let http_client = reqwest::Client::builder()
        .connect_timeout(Duration::from_secs(10))
        .timeout(Duration::from_secs(cfg.request_timeout_s))
        .redirect(reqwest::redirect::Policy::none())
        .build()
        .expect("failed to build reqwest HTTP client");

    let redis_slot: Arc<RwLock<Option<ConnectionManager>>> = Arc::new(RwLock::new(None));
    if cfg.redis_url.is_empty() {
        warn!("REDIS_URL is empty; proxy will run in Python-fallback mode only");
    } else {
        match redis::Client::open(cfg.redis_url.as_str()) {
            Ok(client) => {
                // Attempt an immediate non-fatal connection; retry in background if Redis is not ready yet.
                match redis::aio::ConnectionManager::new(client.clone()).await {
                    Ok(mut conn) => {
                        if let Err(err) = snapshot_state.refresh_from_redis(&mut conn).await {
                            warn!(error = %err, "initial Redis snapshot load failed; will retry");
                        }
                        {
                            let mut guard = redis_slot.write().await;
                            *guard = Some(conn.clone());
                        }
                        snapshot::spawn_refresh_task(
                            snapshot_state.clone(),
                            conn.clone(),
                            cfg.snapshot_refresh_s,
                        );
                        snapshot::spawn_invalidation_listener(
                            snapshot_state.clone(),
                            client,
                            conn,
                        );
                    }
                    Err(err) => {
                        warn!(error = %err, "initial Redis connect failed; retrying in background");
                        let slot = Arc::clone(&redis_slot);
                        let snap = snapshot_state.clone();
                        let refresh_s = cfg.snapshot_refresh_s;
                        tokio::spawn(async move {
                            let mut backoff_s = 1u64;
                            loop {
                                tokio::time::sleep(Duration::from_secs(backoff_s)).await;
                                match redis::aio::ConnectionManager::new(client.clone()).await {
                                    Ok(mut conn) => {
                                        info!("connected to Redis after retry");
                                        if let Err(err) = snap.refresh_from_redis(&mut conn).await {
                                            warn!(error = %err, "post-connect snapshot load failed");
                                        }
                                        {
                                            let mut guard = slot.write().await;
                                            *guard = Some(conn.clone());
                                        }
                                        snapshot::spawn_refresh_task(
                                            snap.clone(),
                                            conn.clone(),
                                            refresh_s,
                                        );
                                        snapshot::spawn_invalidation_listener(snap, client, conn);
                                        break;
                                    }
                                    Err(err) => {
                                        warn!(error = %err, "Redis reconnect attempt failed");
                                        backoff_s = (backoff_s * 2).min(30);
                                    }
                                }
                            }
                        });
                    }
                }
            }
            Err(err) => {
                warn!(error = %err, "invalid REDIS_URL; starting in fallback mode");
            }
        }
    }

    let app_state = AppState {
        rate_limiter: RateLimiter::new(cfg.rate_limit_window_s, cfg.ratelimit_fail_closed),
        config: Arc::clone(&cfg),
        snapshot: snapshot_state,
        redis: redis_slot,
        http_client,
    };

    let app = Router::new()
        .route("/dp-health", get(proxy::dp_health))
        .route("/v1/chat/completions", post(proxy::inference_handler))
        .route("/v1/completions", post(proxy::inference_handler))
        .route("/v1/embeddings", post(proxy::inference_handler))
        .route("/v1/models", get(proxy::inference_handler))
        .fallback(proxy::python_fallback_handler)
        .with_state(app_state);

    let listener = TcpListener::bind(&cfg.proxy_bind)
        .await
        .unwrap_or_else(|e| panic!("failed to bind {}: {e}", cfg.proxy_bind));

    info!(
        bind = %cfg.proxy_bind,
        python_upstream = %cfg.python_upstream_url,
        snapshot_refresh_s = cfg.snapshot_refresh_s,
        ratelimit_fail_closed = cfg.ratelimit_fail_closed,
        "llm_gateway_proxy listening"
    );

    axum::serve(listener, app)
        .with_graceful_shutdown(shutdown_signal())
        .await
        .expect("server exited with error");
}

async fn shutdown_signal() {
    let ctrl_c = async {
        let _ = tokio::signal::ctrl_c().await;
    };

    #[cfg(unix)]
    let terminate = async {
        if let Ok(mut sig) =
            tokio::signal::unix::signal(tokio::signal::unix::SignalKind::terminate())
        {
            sig.recv().await;
        }
    };

    #[cfg(not(unix))]
    let terminate = std::future::pending::<()>();

    tokio::select! {
        _ = ctrl_c => {},
        _ = terminate => {},
    }

    info!("shutdown signal received; draining in-flight requests");
}
