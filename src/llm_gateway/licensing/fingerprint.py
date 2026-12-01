import hashlib
import os
import platform
import uuid
from typing import Optional

_persisted_hardware_id: Optional[str] = None


def set_persisted_hardware_id(hw_id: Optional[str]) -> None:
    """Cache a DB-persisted hardware ID so container rebuilds keep the same seat."""
    global _persisted_hardware_id
    cleaned = (hw_id or "").strip()
    _persisted_hardware_id = cleaned or None


def compute_ephemeral_hardware_id() -> str:
    """Compute SHA-256 fingerprint from the current host and MAC address."""
    node = hex(uuid.getnode())
    host = platform.node()
    return hashlib.sha256(f"{host}:{node}".encode("utf-8")).hexdigest()


def generate_hardware_id() -> str:
    """Return a deterministic hardware ID, preferring pinned env or persisted ID
    over ephemeral container host/MAC values."""
    env_id = os.getenv("LICENCIA_HARDWARE_ID", "").strip()
    if env_id:
        return env_id
    if _persisted_hardware_id:
        return _persisted_hardware_id
    return compute_ephemeral_hardware_id()


def is_localhost_bypass(hardware_id: str | None) -> bool:
    """Check if the hardware ID represents a local development / community bypass."""
    if not hardware_id or not isinstance(hardware_id, str):
        return False
    return hardware_id.strip().lower() in ("localhost", "127.0.0.1", "::1")
