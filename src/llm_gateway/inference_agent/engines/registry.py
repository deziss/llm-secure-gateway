"""Plugin registry for Universal Inference Intelligence Agent engine adapters."""
from __future__ import annotations

import threading
from typing import Any

from ..models import InferenceTelemetrySnapshot, ResidencySample, TierTransferStats
from .base import EngineAdapter
from .custom import CustomAdapter
from .llamacpp import LlamaCppAdapter
from .ollama import OllamaAdapter
from .sglang import SglangAdapter
from .tgi import TgiAdapter
from .triton import TritonAdapter
from .vllm import VllmAdapter


class EngineAdapterRegistry:
    """Thread-safe registry mapping engine names to ``EngineAdapter`` plugins."""

    def __init__(self, *, load_builtins: bool = True) -> None:
        self._lock = threading.RLock()
        self._adapters: dict[str, EngineAdapter] = {}
        if load_builtins:
            for adapter in (
                VllmAdapter(),
                SglangAdapter(),
                OllamaAdapter(),
                TritonAdapter(),
                TgiAdapter(),
                LlamaCppAdapter(),
                CustomAdapter(),
            ):
                self.register(adapter)

    def register(self, adapter: EngineAdapter, *, replace: bool = True) -> None:
        name = (adapter.engine_name or "").strip().lower()
        if not name:
            raise ValueError("EngineAdapter.engine_name must be a non-empty string")
        with self._lock:
            if not replace and name in self._adapters:
                raise ValueError(f"Engine adapter '{name}' is already registered")
            self._adapters[name] = adapter

    def unregister(self, engine_name: str) -> bool:
        key = (engine_name or "").strip().lower()
        with self._lock:
            return self._adapters.pop(key, None) is not None

    def get(self, engine_name: str) -> EngineAdapter | None:
        key = (engine_name or "").strip().lower()
        with self._lock:
            return self._adapters.get(key)

    def list_engines(self) -> list[str]:
        with self._lock:
            return sorted(self._adapters.keys())

    def detect(self, payload: str | dict[str, Any] | list[Any]) -> EngineAdapter | None:
        """Auto-detect an adapter for ``payload`` (custom adapters checked last)."""
        with self._lock:
            ordered = list(self._adapters.values())
        non_custom = [a for a in ordered if a.engine_name != "custom"]
        custom = [a for a in ordered if a.engine_name == "custom"]
        for adapter in non_custom + custom:
            if adapter.can_parse(payload):
                return adapter
        return None

    def parse(
        self,
        engine_name: str | None,
        payload: str | dict[str, Any] | list[Any],
        *,
        host_id: str = "local",
        runtime: str = "native",
        container_id: str | None = None,
        model: str | None = None,
        timestamp: float | None = None,
    ) -> list[InferenceTelemetrySnapshot]:
        adapter = self.get(engine_name) if engine_name else self.detect(payload)
        if adapter is None:
            if engine_name:
                raise KeyError(f"No inference adapter registered for engine '{engine_name}'")
            return []
        return adapter.parse(
            payload,
            host_id=host_id,
            runtime=runtime,
            container_id=container_id,
            model=model,
            timestamp=timestamp,
        )

    def extract_residency(
        self,
        engine_name: str | None,
        payload: str | dict[str, Any] | list[Any],
        *,
        host_id: str = "local",
        model: str | None = None,
        timestamp: float | None = None,
    ) -> list[ResidencySample]:
        adapter = self.get(engine_name) if engine_name else self.detect(payload)
        if adapter is None:
            return []
        return adapter.extract_residency(
            payload, host_id=host_id, model=model, timestamp=timestamp
        )

    def extract_transfers(
        self,
        engine_name: str | None,
        payload: str | dict[str, Any] | list[Any],
        *,
        host_id: str = "local",
        model: str | None = None,
        timestamp: float | None = None,
    ) -> list[TierTransferStats]:
        adapter = self.get(engine_name) if engine_name else self.detect(payload)
        if adapter is None:
            return []
        return adapter.extract_transfers(
            payload, host_id=host_id, model=model, timestamp=timestamp
        )


_default_registry = EngineAdapterRegistry(load_builtins=True)


def get_default_registry() -> EngineAdapterRegistry:
    """Return the process-wide default ``EngineAdapterRegistry``."""
    return _default_registry


def register_adapter(adapter: EngineAdapter, *, replace: bool = True) -> None:
    """Register a plugin adapter in the default registry."""
    _default_registry.register(adapter, replace=replace)
