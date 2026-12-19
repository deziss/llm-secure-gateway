"""Redis Context Manager (RCM) for tenant-isolated, APC-safe LLM context management."""
from .compactor import build_epoch_prompt, compact_messages, compaction_loop, enqueue_compaction
from .manager import ContextPlan, prepare_context, record_upstream_cache_usage
from .metrics import snapshot as metrics_snapshot
from .retrieval import RetrievedMemory, extract_identifiers, format_retrieved_block, rank_memories
from .session import (
    classify_relation,
    compute_prefix_hashes,
    resolve_session_id,
    stable_prefix_hash,
    tenant_hash,
)
from .settings import VALID_MODES, ContextConfig, default_config, load_context_config
from .store import ContextStore
from .tokens import count_tokens, estimate_messages_tokens
from .tool_clear import ArchivedBlob, ClearResult, clear_stale_tool_results

__all__ = [
    "ArchivedBlob",
    "ClearResult",
    "ContextConfig",
    "ContextPlan",
    "ContextStore",
    "RetrievedMemory",
    "VALID_MODES",
    "build_epoch_prompt",
    "classify_relation",
    "clear_stale_tool_results",
    "compact_messages",
    "compaction_loop",
    "compute_prefix_hashes",
    "count_tokens",
    "default_config",
    "enqueue_compaction",
    "estimate_messages_tokens",
    "extract_identifiers",
    "format_retrieved_block",
    "load_context_config",
    "metrics_snapshot",
    "prepare_context",
    "rank_memories",
    "record_upstream_cache_usage",
    "resolve_session_id",
    "stable_prefix_hash",
    "tenant_hash",
]
