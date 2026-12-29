"""Engine adapter plugin package for the Universal Inference Intelligence Agent."""
from .base import EngineAdapter
from .custom import CustomAdapter
from .llamacpp import LlamaCppAdapter
from .ollama import OllamaAdapter
from .registry import EngineAdapterRegistry, get_default_registry, register_adapter
from .sglang import SglangAdapter
from .tgi import TgiAdapter
from .triton import TritonAdapter
from .vllm import VllmAdapter

__all__ = [
    "EngineAdapter",
    "EngineAdapterRegistry",
    "get_default_registry",
    "register_adapter",
    "VllmAdapter",
    "SglangAdapter",
    "OllamaAdapter",
    "TritonAdapter",
    "TgiAdapter",
    "LlamaCppAdapter",
    "CustomAdapter",
]
