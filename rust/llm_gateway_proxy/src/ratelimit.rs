//! Atomic Redis sliding-window RPM rate limiter.

use std::sync::atomic::{AtomicU64, Ordering};
use std::time::{SystemTime, UNIX_EPOCH};

use redis::aio::ConnectionManager;
use redis::Script;
use tracing::warn;

const SLIDING_WINDOW_LUA: &str = r#"
local key = KEYS[1]
local now_ms = tonumber(ARGV[1])
local window_ms = tonumber(ARGV[2])
local limit = tonumber(ARGV[3])
local member = ARGV[4]
local ttl_s = tonumber(ARGV[5])

local cutoff = now_ms - window_ms
redis.call('ZREMRANGEBYSCORE', key, '-inf', cutoff)
local count = redis.call('ZCARD', key)
if count >= limit then
  local oldest = redis.call('ZRANGE', key, 0, 0, 'WITHSCORES')
  local reset_ms = window_ms
  if #oldest >= 2 then
    reset_ms = math.max(1, (tonumber(oldest[2]) + window_ms) - now_ms)
  end
  return {0, 0, reset_ms}
end
redis.call('ZADD', key, now_ms, member)
redis.call('EXPIRE', key, ttl_s)
return {1, limit - count - 1, window_ms}
"#;

static MEMBER_SEQ: AtomicU64 = AtomicU64::new(0);

#[derive(Debug, Clone)]
pub enum RateLimitDecision {
    #[allow(dead_code)]
    Allowed { remaining: u64 },
    Limited { retry_after_s: u64 },
}

#[derive(Clone)]
pub struct RateLimiter {
    script: Script,
    window_s: u64,
    fail_closed: bool,
}

impl RateLimiter {
    pub fn new(window_s: u64, fail_closed: bool) -> Self {
        Self {
            script: Script::new(SLIDING_WINDOW_LUA),
            window_s: window_s.max(1),
            fail_closed,
        }
    }

    /// Enforce a per-key sliding-window RPM limit stored under `gw:dp:rl:<key_hash>`.
    ///
    /// A limit of `0` disables enforcement for that key.
    pub async fn check(
        &self,
        conn: Option<&ConnectionManager>,
        key_hash: &str,
        limit: u64,
    ) -> RateLimitDecision {
        if limit == 0 {
            return RateLimitDecision::Allowed { remaining: 0 };
        }

        let Some(base_conn) = conn else {
            return if self.fail_closed {
                warn!("rate limiter has no Redis connection; failing closed");
                RateLimitDecision::Limited { retry_after_s: 1 }
            } else {
                RateLimitDecision::Allowed { remaining: limit }
            };
        };

        let mut c = base_conn.clone();
        let now = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap_or_default();
        let now_ms = now.as_millis() as i64;
        let window_ms = (self.window_s as i64).saturating_mul(1000);
        let seq = MEMBER_SEQ.fetch_add(1, Ordering::Relaxed);
        let member = format!("{}:{}:{}", now.as_nanos(), std::process::id(), seq);
        let ttl_s = (self.window_s + 5) as i64;
        let redis_key = format!("gw:dp:rl:{key_hash}");

        let result: Result<(i64, i64, i64), redis::RedisError> = self
            .script
            .key(&redis_key)
            .arg(now_ms)
            .arg(window_ms)
            .arg(limit as i64)
            .arg(&member)
            .arg(ttl_s)
            .invoke_async(&mut c)
            .await;

        match result {
            Ok((allowed, remaining, reset_ms)) => {
                if allowed == 1 {
                    RateLimitDecision::Allowed {
                        remaining: remaining.max(0) as u64,
                    }
                } else {
                    let retry_after_s = ((reset_ms.max(1) + 999) / 1000) as u64;
                    RateLimitDecision::Limited {
                        retry_after_s: retry_after_s.max(1),
                    }
                }
            }
            Err(err) => {
                if self.fail_closed {
                    warn!(error = %err, "Redis rate-limit check failed; failing closed");
                    RateLimitDecision::Limited { retry_after_s: 1 }
                } else {
                    warn!(error = %err, "Redis rate-limit check failed; failing open");
                    RateLimitDecision::Allowed { remaining: limit }
                }
            }
        }
    }
}
