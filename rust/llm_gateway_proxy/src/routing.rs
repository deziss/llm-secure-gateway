//! Weighted BLAKE2b rendezvous (HRW) routing matching `prefix_aware.py`.

use blake2::digest::consts::U8;
use blake2::{Blake2b, Digest};

use crate::snapshot::{Policies, RouteRecord, Snapshot};

type Blake2b64 = Blake2b<U8>;

#[derive(Debug, Clone)]
pub enum RouteDecision {
    Rust(RouteRecord),
    PythonFallback(&'static str),
}

/// Weighted rendezvous (HRW) score matching `prefix_aware.rendezvous_rank`:
///
/// ```text
/// d = blake2b(f"{key}|{name}".encode("utf-8"), digest_size=8).digest()
/// u = (int.from_bytes(d, "big") + 1) / (2**64 + 1)
/// score = -weight / ln(u)
/// ```
pub fn rendezvous_rank(key: &str, name: &str, weight: f64) -> f64 {
    let mut hasher = Blake2b64::new();
    hasher.update(key.as_bytes());
    hasher.update(b"|");
    hasher.update(name.as_bytes());
    let digest = hasher.finalize();

    let mut raw = [0u8; 8];
    raw.copy_from_slice(&digest[..8]);
    let n = u64::from_be_bytes(raw) as u128;
    let u = ((n + 1) as f64) / (((1u128 << 64) + 1) as f64);
    let w = weight.max(1.0);
    -w / u.ln()
}

/// Return a Python fallback reason if global policies prohibit Rust execution
/// for `path`, before authenticating or touching rate limits.
pub fn policy_fallback_reason(policies: &Policies, loaded: bool, path: &str) -> Option<&'static str> {
    if !loaded {
        return Some("snapshot_unavailable");
    }
    if !policies.rust_proxy_enabled {
        return Some("rust_proxy_disabled");
    }
    if policies.guardrails_enabled {
        return Some("guardrails_enabled");
    }
    if policies
        .passthrough_prefixes
        .iter()
        .any(|prefix| !prefix.is_empty() && path.starts_with(prefix))
    {
        return Some("passthrough_prefix");
    }
    None
}

/// Select a Rust-eligible route using weighted BLAKE2b rendezvous hashing, or
/// fall back to Python when no eligible route matches.
pub fn select_route(
    snapshot: &Snapshot,
    path: &str,
    model: Option<&str>,
    routing_key: &str,
) -> RouteDecision {
    if let Some(reason) = policy_fallback_reason(&snapshot.policies, snapshot.loaded, path) {
        return RouteDecision::PythonFallback(reason);
    }

    let mut best: Option<(f64, &RouteRecord)> = None;
    for route in &snapshot.routes {
        if route.requires_python {
            continue;
        }
        if route.base_url.trim().is_empty() {
            continue;
        }
        if !endpoint_allowed(route, path) {
            continue;
        }
        if !model_allowed(route, model) {
            continue;
        }

        let score = rendezvous_rank(routing_key, &route.name, route.weight.max(1) as f64);
        let replace = match best {
            None => true,
            Some((best_score, best_route)) => {
                score > best_score || (score == best_score && route.name < best_route.name)
            }
        };
        if replace {
            best = Some((score, route));
        }
    }

    match best {
        Some((_, route)) => RouteDecision::Rust(route.clone()),
        None => RouteDecision::PythonFallback("no_eligible_rust_route"),
    }
}

fn endpoint_allowed(route: &RouteRecord, path: &str) -> bool {
    if route.allowed_endpoints.is_empty() {
        return true;
    }
    route.allowed_endpoints.iter().any(|ep| {
        let e = ep.trim();
        e == "*" || e == path || path.trim_start_matches("/v1/") == e.trim_start_matches("/v1/")
    })
}

fn model_allowed(route: &RouteRecord, model: Option<&str>) -> bool {
    let Some(requested) = model else {
        // Endpoints without a model field (e.g. GET /v1/models) match any Rust route.
        return true;
    };
    if route.models.is_empty() {
        return true;
    }
    route.models.iter().any(|m| {
        let candidate = m.trim();
        candidate == "*" || candidate == requested
    })
}
