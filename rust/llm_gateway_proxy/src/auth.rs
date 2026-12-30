//! API key authentication against the replicated `gw:dp:keys` snapshot.

use chrono::{DateTime, Utc};
use http::HeaderMap;
use sha2::{Digest, Sha256};

use crate::snapshot::{KeyRecord, Snapshot};

#[derive(Debug, Clone)]
pub enum AuthDecision {
    Allow(KeyRecord, String),
    FallbackToPython(&'static str),
    Unauthorized(&'static str),
}

/// Extract an API key from `x-api-key` or `Authorization: Bearer <token>`.
pub fn extract_api_key(headers: &HeaderMap) -> Option<&str> {
    if let Some(val) = headers.get("x-api-key").and_then(|v| v.to_str().ok()) {
        let trimmed = val.trim();
        if !trimmed.is_empty() {
            return Some(trimmed);
        }
    }

    if let Some(val) = headers.get(http::header::AUTHORIZATION).and_then(|v| v.to_str().ok()) {
        let trimmed = val.trim();
        if trimmed.len() > 7
            && trimmed.is_char_boundary(7)
            && trimmed[..7].eq_ignore_ascii_case("bearer ")
        {
            let token = trimmed[7..].trim();
            if !token.is_empty() {
                return Some(token);
            }
        }
    }

    None
}

/// Compute lowercase hex SHA-256 hash matching `gw:dp:keys` map keys.
pub fn hash_api_key(raw_key: &str) -> String {
    let digest = Sha256::digest(raw_key.as_bytes());
    hex::encode(digest)
}

/// Authenticate a request for `endpoint` using the current snapshot.
///
/// Missing keys, unloaded snapshots, or unknown hashes fall back to Python so
/// JWT/session auth, newly issued keys, and canonical error formatting remain
/// intact in the control plane.
pub fn authenticate(headers: &HeaderMap, snapshot: &Snapshot, endpoint: &str) -> AuthDecision {
    if !snapshot.loaded {
        return AuthDecision::FallbackToPython("snapshot_unavailable");
    }

    let raw_key = match extract_api_key(headers) {
        Some(k) => k,
        None => return AuthDecision::FallbackToPython("missing_api_key"),
    };

    let key_hash = hash_api_key(raw_key);
    let record = match snapshot.keys.get(&key_hash) {
        Some(r) => r,
        None => return AuthDecision::FallbackToPython("key_not_in_snapshot"),
    };

    if !record.is_active {
        return AuthDecision::Unauthorized("api_key_inactive");
    }

    if let Some(expires_at) = record.expires_at.as_deref() {
        let trimmed = expires_at.trim();
        if !trimmed.is_empty() {
            match DateTime::parse_from_rfc3339(trimmed) {
                Ok(exp) => {
                    if exp.with_timezone(&Utc) <= Utc::now() {
                        return AuthDecision::Unauthorized("api_key_expired");
                    }
                }
                Err(_) => return AuthDecision::FallbackToPython("invalid_expires_at"),
            }
        }
    }

    if !scope_allowed(&record.scopes, endpoint) {
        return AuthDecision::Unauthorized("insufficient_scope");
    }

    AuthDecision::Allow(record.clone(), key_hash)
}

fn scope_allowed(scopes: &[String], endpoint: &str) -> bool {
    let endpoint_scopes: &[&str] = match endpoint {
        "/v1/chat/completions" => &["chat", "chat:completions", "llm:chat"],
        "/v1/completions" => &["chat", "completions", "llm:chat", "llm:completions"],
        "/v1/embeddings" => &["embeddings", "llm:embed", "llm:embeddings"],
        "/v1/models" => &["models", "models:read", "llm:models", "llm:read", "read_only"],
        _ => &[],
    };

    scopes.iter().any(|raw| {
        let s = raw.trim();
        if s == "*" || s == "llm:*" {
            return true;
        }
        endpoint_scopes.iter().any(|allowed| s.eq_ignore_ascii_case(allowed))
    })
}
