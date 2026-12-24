"""Kubernetes / llm-d / vLLM KV-events normalization and pod-to-backend mapping.

Allows vLLM pods (or an llm-d InferencePool sidecar/router) to push serving-layer
KV-cache events without requiring Kubernetes operator changes on the gateway:

- Accepts native ``stored`` / ``evicted`` / ``cleared`` events AND vLLM / llm-d
  envelopes: ``BlockStored``, ``BlockRemoved``, ``AllBlocksCleared``.
- Maps ``pod_ip`` or ``pod_name`` back to the matching gateway backend name using
  the poller snapshot's K8s cluster/pod links and backend URLs.
"""
from __future__ import annotations

import time
from typing import Any, Mapping, Optional, Sequence
from urllib.parse import urlsplit

from .kv_events import KvBlockEvent

_EVENT_ALIASES: dict[str, str] = {
    "stored": "stored",
    "blockstored": "stored",
    "block_stored": "stored",
    "evicted": "evicted",
    "blockremoved": "evicted",
    "block_removed": "evicted",
    "cleared": "cleared",
    "allblockscleared": "cleared",
    "all_blocks_cleared": "cleared",
}


def build_pod_backend_index(snapshot: Optional[Mapping[str, Any]]) -> dict[str, str]:
    """Build a mapping from pod IP / pod name / server host IP -> gateway backend name."""
    index: dict[str, str] = {}
    if not isinstance(snapshot, Mapping):
        return index

    for srv in snapshot.get("servers") or []:
        if not isinstance(srv, Mapping):
            continue
        name = str(srv.get("name") or "").strip()
        if not name:
            continue
        index[name] = name
        url = str(srv.get("url") or "").strip()
        if url:
            host = urlsplit(url).hostname
            if host:
                index[host] = name
        k8s_link = srv.get("k8s")
        if isinstance(k8s_link, Mapping):
            for key in ("pod", "pod_name", "pod_ip", "service"):
                val = str(k8s_link.get(key) or "").strip()
                if val:
                    index[val] = name

    for cluster in snapshot.get("clusters") or []:
        if not isinstance(cluster, Mapping):
            continue
        workloads = cluster.get("workloads") or {}
        pods = workloads.get("pods") if isinstance(workloads, Mapping) else cluster.get("pods")
        for pod in pods or []:
            if not isinstance(pod, Mapping):
                continue
            linked = str(pod.get("backend") or pod.get("server") or "").strip()
            if not linked:
                continue
            for key in ("name", "pod_ip", "ip"):
                val = str(pod.get(key) or "").strip()
                if val:
                    index[val] = linked

    return index


def resolve_backend_name(
    raw: Mapping[str, Any],
    pod_index: Optional[Mapping[str, str]] = None,
) -> Optional[str]:
    """Resolve the gateway backend name from a vLLM / llm-d / K8s event dict."""
    idx = pod_index or {}
    for key in ("backend", "server", "pod_ip", "pod_name", "pod", "host"):
        val = str(raw.get(key) or "").strip()
        if not val:
            continue
        if val in idx:
            return idx[val]
        if key in ("backend", "server"):
            return val
    return None


def normalize_vllm_kv_events(
    payload: Mapping[str, Any],
    *,
    pod_index: Optional[Mapping[str, str]] = None,
    default_backend: Optional[str] = None,
    default_model: str = "",
) -> list[KvBlockEvent]:
    """Normalize a vLLM / llm-d KV-Events JSON payload into :class:`KvBlockEvent` items.

    Supports both a single event dict and ``{"events": [...]}`` batches.
    """
    items: Sequence[Any]
    if isinstance(payload.get("events"), list):
        items = payload["events"]
    else:
        items = (payload,)

    now = time.time()
    out: list[KvBlockEvent] = []
    for raw in items:
        if not isinstance(raw, Mapping):
            continue
        raw_type = str(raw.get("type") or raw.get("event") or raw.get("kind") or "").strip().lower()
        event_type = _EVENT_ALIASES.get(raw_type)
        if not event_type:
            continue

        backend = resolve_backend_name(raw, pod_index) or default_backend
        if not backend:
            continue

        model = str(raw.get("model") or default_model or "").strip()
        ts_raw = raw.get("timestamp")
        try:
            ts = float(ts_raw) if ts_raw is not None else now
        except (TypeError, ValueError):
            ts = now

        if event_type == "cleared":
            out.append(KvBlockEvent(backend=backend, model=model, block_hash="", event="cleared", timestamp=ts))
            continue

        hashes = raw.get("block_hashes")
        if isinstance(hashes, list) and hashes:
            for h in hashes:
                hs = str(h).strip()
                if hs:
                    out.append(
                        KvBlockEvent(backend=backend, model=model, block_hash=hs, event=event_type, timestamp=ts)  # type: ignore[arg-type]
                    )
        else:
            hs = str(raw.get("block_hash") or "").strip()
            if hs:
                out.append(
                    KvBlockEvent(backend=backend, model=model, block_hash=hs, event=event_type, timestamp=ts)  # type: ignore[arg-type]
                )
    return out
