//! Environment-driven configuration for `llm_gateway_proxy`.

use std::env;

#[derive(Debug, Clone)]
pub struct Config {
    pub proxy_bind: String,
    pub python_upstream_url: String,
    pub redis_url: String,
    pub snapshot_refresh_s: u64,
    pub request_timeout_s: u64,
    pub rate_limit_window_s: u64,
    pub usage_stream_maxlen: usize,
    pub ratelimit_fail_closed: bool,
}

impl Config {
    pub fn from_env() -> Self {
        let proxy_bind = env_str("PROXY_BIND", "0.0.0.0:8080");
        let python_upstream_url = env_str("PYTHON_UPSTREAM_URL", "http://gateway-1:8000")
            .trim_end_matches('/')
            .to_string();
        let redis_url = env_str("REDIS_URL", "");
        let snapshot_refresh_s = env_u64("SNAPSHOT_REFRESH_S", 30).max(1);
        let request_timeout_s = env_u64("REQUEST_TIMEOUT_S", 300).max(1);
        let rate_limit_window_s = env_u64("RATE_LIMIT_WINDOW_S", 60).max(1);
        let usage_stream_maxlen = env_usize("USAGE_STREAM_MAXLEN", 100_000).max(1);
        let ratelimit_fail_closed = env_bool("RATELIMIT_FAIL_CLOSED", false);

        Self {
            proxy_bind,
            python_upstream_url,
            redis_url,
            snapshot_refresh_s,
            request_timeout_s,
            rate_limit_window_s,
            usage_stream_maxlen,
            ratelimit_fail_closed,
        }
    }
}

fn env_str(name: &str, default: &str) -> String {
    match env::var(name) {
        Ok(val) => {
            let trimmed = val.trim();
            if trimmed.is_empty() {
                default.to_string()
            } else {
                trimmed.to_string()
            }
        }
        Err(_) => default.to_string(),
    }
}

fn env_u64(name: &str, default: u64) -> u64 {
    env::var(name)
        .ok()
        .and_then(|v| v.trim().parse::<u64>().ok())
        .unwrap_or(default)
}

fn env_usize(name: &str, default: usize) -> usize {
    env::var(name)
        .ok()
        .and_then(|v| v.trim().parse::<usize>().ok())
        .unwrap_or(default)
}

fn env_bool(name: &str, default: bool) -> bool {
    match env::var(name) {
        Ok(v) => match v.trim().to_ascii_lowercase().as_str() {
            "1" | "true" | "yes" | "on" => true,
            "0" | "false" | "no" | "off" => false,
            _ => default,
        },
        Err(_) => default,
    }
}
