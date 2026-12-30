"""GPU collectors: NVIDIA via NVML (pynvml), AMD via amdsmi or the rocm-smi CLI.

Each collector returns a list of GPU dicts:
  index, uuid, name, vendor, util_pct, mem_used_mib, mem_total_mib,
  temp_c, power_w, power_limit_w, processes: [{pid, used_mib}]
Values that the driver does not provide are None. Collectors never raise from sample().
"""
from __future__ import annotations

import json
import logging
import math
import re
import shutil
import subprocess
import time
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

MIB = 1024 * 1024
_NOT_AVAILABLE_BYTES = 2**60  # NVML returns a huge sentinel when per-process memory is unknown


def _safe(fn, default=None):
    try:
        return fn()
    except Exception:
        return default


def _num(v: Any) -> Optional[float]:
    """float(v), or None for anything that is not a number (amdsmi says "N/A" for unsupported)."""
    if v is None or isinstance(v, bool):
        return None
    try:
        value = float(v)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def _text(v: Any) -> Optional[str]:
    if isinstance(v, bytes):
        v = v.decode("utf-8", "replace")
    return str(v) if v else None


class NvidiaCollector:
    """NVML via the `pynvml` module (nvidia-ml-py). Pass `nvml` to inject a fake in tests."""

    REINIT_SECONDS = 60.0  # how often to try a new NVML session while every GPU is failing

    def __init__(self, nvml: Any = None, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._next_reinit = 0.0
        if nvml is None:
            import pynvml as nvml  # type: ignore[import-not-found]
        self._nvml = nvml
        nvml.nvmlInit()
        try:
            self._count = nvml.nvmlDeviceGetCount()
        except BaseException:
            # nvmlInit() took a driver reference; dropping the object without
            # nvmlShutdown() would leak it for the life of the process.
            _safe(nvml.nvmlShutdown)
            raise

    def close(self) -> None:
        _safe(self._nvml.nvmlShutdown)

    def sample(self) -> list[dict]:
        out = self._read()
        if out or not self._count or self._clock() < self._next_reinit:
            return out
        # Every GPU failed: the driver was probably reloaded or upgraded under us, which
        # invalidates this NVML session for good. Open a new one rather than report no GPUs forever.
        self._next_reinit = self._clock() + self.REINIT_SECONDS
        logger.warning("all %d NVIDIA GPUs unreadable; restarting NVML", self._count)
        _safe(self._nvml.nvmlShutdown)
        try:
            self._nvml.nvmlInit()
            self._count = self._nvml.nvmlDeviceGetCount()
        except Exception as e:
            logger.warning("NVML restart failed: %s", e)
            return out
        return self._read()

    def _read(self) -> list[dict]:
        n = self._nvml
        out: list[dict] = []
        for i in range(self._count):
            try:
                h = n.nvmlDeviceGetHandleByIndex(i)
                rates = _safe(lambda: n.nvmlDeviceGetUtilizationRates(h))
                util = getattr(rates, "gpu", None)
                mem_util = getattr(rates, "memory", None)
                mem = _safe(lambda: n.nvmlDeviceGetMemoryInfo(h))
                procs = []
                for p in _safe(lambda: n.nvmlDeviceGetComputeRunningProcesses(h), []) or []:
                    used = getattr(p, "usedGpuMemory", None)
                    procs.append({
                        "pid": int(p.pid),
                        "used_mib": used / MIB if used and used < _NOT_AVAILABLE_BYTES else None,
                    })
                out.append({
                    "index": i,
                    "uuid": _text(_safe(lambda: n.nvmlDeviceGetUUID(h))),
                    "name": _text(_safe(lambda: n.nvmlDeviceGetName(h))),
                    "vendor": "nvidia",
                    "util_pct": float(util) if util is not None else None,
                    "mem_util_pct": float(mem_util) if mem_util is not None else None,
                    "mem_used_mib": mem.used / MIB if mem else None,
                    "mem_total_mib": mem.total / MIB if mem else None,
                    "temp_c": _safe(lambda: n.nvmlDeviceGetTemperature(h, 0)),
                    "power_w": _safe(lambda: n.nvmlDeviceGetPowerUsage(h) / 1000.0),
                    "power_limit_w": _safe(lambda: n.nvmlDeviceGetEnforcedPowerLimit(h) / 1000.0),
                    "processes": procs,
                })
            except Exception as e:  # one bad device must not hide the others
                logger.warning("nvml read failed for gpu %s: %s", i, e)
        return out


# Per-process VRAM fields, best first. ROCm renamed these in nearly every release
# (gpu_memory_usage -> mem_vram_usage -> mem_gttr_usage / mem_socket_usage), so we take the
# first key present instead of guessing a version.
_AMD_MEM_KEYS = ("mem_vram_usage", "gpu_memory_usage", "mem_gttr_usage", "mem_socket_usage")


def _amd_pid(entry: dict) -> Optional[int]:
    for key in ("pid", "process_id", "process_pid"):
        value = entry.get(key)
        if isinstance(value, int) and value > 0:
            return value
    return None


def _amd_mib(entry: dict) -> Optional[float]:
    for key in _AMD_MEM_KEYS:
        value = _num(entry.get(key))
        if value is not None:
            return value  # amdsmi reports MB, same as its vram fields
    usage = entry.get("memory_usage")  # current amdsmi: a nested dict, in bytes
    vram = _num(usage.get("vram_mem")) if isinstance(usage, dict) else None
    return vram / MIB if vram is not None else None


def _amd_temp(a: Any, handle: Any) -> Optional[float]:
    """Hotspot temperature in Celsius, else edge. MI300 has no edge sensor."""
    metric = _safe(lambda: a.AmdSmiTemperatureMetric.CURRENT)
    for sensor in ("HOTSPOT", "JUNCTION", "EDGE"):
        value = _num(_safe(lambda: a.amdsmi_get_temp_metric(
            handle, getattr(a.AmdSmiTemperatureType, sensor), metric)))
        if value:
            # Documented as millidegrees, but releases differ on it.
            return value / 1000.0 if value > 1000 else value
    return None


def _amd_power(power: dict) -> Optional[float]:
    # MI300 and later fill current_socket_power; older cards fill average_socket_power.
    for key in ("current_socket_power", "average_socket_power", "socket_power"):
        value = _num(power.get(key))
        if value:
            return value
    return _num(power.get("average_socket_power"))


class AmdCollector:
    """AMD via `amdsmi` when importable, else the `rocm-smi --json` CLI (no process list).

    Per-process VRAM is attempted on the amdsmi path only, and only through `getattr` because
    the API name changed in every ROCm series (`amdsmi_get_gpu_process_list`,
    `amdsmi_get_processlist`, `amdsmi_get_process_list` all exist somewhere). Every call is
    `_safe`-wrapped, so an unknown ROCm version yields `processes: []` rather than an error.
    The rocm-smi CLI path has no per-GPU pid accounting at all and always returns `[]`.
    On AMD, engines that the per-process list cannot name (Ray actors, the ollama runner,
    containerised servers) are therefore attributed through the top-level `engines` list,
    which reports the models each engine serves regardless of how opaque its pid looks.
    """

    ROCM_SMI_CMD = ["rocm-smi", "--showuse", "--showmeminfo", "vram", "--showpids", "--json"]

    def __init__(self, amdsmi: Any = None, rocm_smi_path: Optional[str] = None) -> None:
        self._amdsmi = None
        self._rocm = None
        self._handles: list[Any] = []
        try:
            if amdsmi is None:
                import amdsmi  # type: ignore[import-not-found]
            amdsmi.amdsmi_init()
            # Only publish _amdsmi once the handles are known too: sample() picks the
            # backend from _amdsmi, so setting it first would strand a collector whose
            # handle list is missing instead of letting it fall back to rocm-smi.
            handles = list(amdsmi.amdsmi_get_processor_handles())
            self._handles = handles
            self._amdsmi = amdsmi
        except ImportError:
            self._rocm = rocm_smi_path or shutil.which("rocm-smi")
        except Exception as e:
            logger.warning("amdsmi init failed (%s); trying rocm-smi", e)
            self._amdsmi = None
            self._handles = []
            self._rocm = rocm_smi_path or shutil.which("rocm-smi")

    @property
    def available(self) -> bool:
        return self._amdsmi is not None or self._rocm is not None

    def close(self) -> None:
        if self._amdsmi is not None:
            _safe(self._amdsmi.amdsmi_shutdown)

    def sample(self) -> list[dict]:
        if self._amdsmi is not None:
            return self._sample_amdsmi()
        if self._rocm:
            return self._sample_rocm()
        return []

    def _sample_amdsmi(self) -> list[dict]:
        a = self._amdsmi
        out = []
        for i, h in enumerate(self._handles):
            act = _safe(lambda: a.amdsmi_get_gpu_activity(h), {}) or {}
            vram = _safe(lambda: a.amdsmi_get_gpu_vram_usage(h), {}) or {}
            power = _safe(lambda: a.amdsmi_get_power_info(h), {}) or {}
            out.append({
                "index": i,
                "uuid": _text(_safe(lambda: a.amdsmi_get_gpu_device_uuid(h))),
                "name": _text(_safe(lambda: a.amdsmi_get_gpu_asic_info(h).get("market_name"))),
                "vendor": "amd",
                "util_pct": _num(act.get("gfx_activity")),
                "mem_used_mib": _num(vram.get("vram_used")),   # amdsmi reports MB
                "mem_total_mib": _num(vram.get("vram_total")),
                "temp_c": _amd_temp(a, h),
                "power_w": _amd_power(power),
                "power_limit_w": None,
                "processes": _safe(lambda: self._processes(a, h), []) or [],
            })
        return out

    def _processes(self, a: Any, handle: Any) -> list[dict]:
        """([{pid, used_mib}], sorted by pid) for one AMD GPU; [] when ROCm says nothing."""
        rows: list[dict] = []
        for name in ("amdsmi_get_gpu_process_list", "amdsmi_get_gpu_process_info",
                     "amdsmi_get_processlist_on_handle"):
            fn = getattr(a, name, None)
            if callable(fn):
                rows = _safe(lambda: list(fn(handle) or []), []) or []
                if rows:
                    break
        if not rows:  # global variant: entries carry a per-handle breakdown we can filter
            fn = getattr(a, "amdsmi_get_process_list", None) or getattr(a, "amdsmi_get_processlist", None)
            if callable(fn):
                for entry in _safe(lambda: list(fn() or []), []) or []:
                    if not isinstance(entry, dict):
                        continue
                    infos = entry.get("process_info")
                    if not isinstance(infos, list):
                        continue
                    for info in infos:
                        if isinstance(info, dict) and info.get("gpu_handle") == handle:
                            merged = dict(info)
                            merged.update({k: v for k, v in entry.items() if k != "process_info"})
                            rows.append(merged)
                    if rows:
                        break
        out: list[dict] = []
        for entry in rows:
            if not isinstance(entry, dict):
                continue
            pid, mib = _amd_pid(entry), _amd_mib(entry)
            if pid is not None and mib is not None:
                out.append({"pid": pid, "used_mib": mib})
        out.sort(key=lambda p: p["pid"] if isinstance(p.get("pid"), int) else 0)
        return out

    def _sample_rocm(self) -> list[dict]:
        try:
            res = subprocess.run([self._rocm, *self.ROCM_SMI_CMD[1:]], capture_output=True, text=True,
                                 timeout=5, check=False)
            data = json.loads(res.stdout or "{}")
        except (OSError, subprocess.SubprocessError, ValueError) as e:
            logger.warning("rocm-smi failed: %s", e)
            return []
        out = []
        for key, fields in data.items():
            m = re.fullmatch(r"card(\d+)", key)
            if not m or not isinstance(fields, dict):
                continue

            def field(prefix: str) -> Optional[float]:
                for k, v in fields.items():
                    if k.startswith(prefix):
                        try:
                            return float(v)
                        except (TypeError, ValueError):
                            return None
                return None

            total_b = field("VRAM Total Memory (B)")
            used_b = field("VRAM Total Used Memory (B)")
            out.append({
                "index": int(m.group(1)),
                "uuid": None,
                "name": None,
                "vendor": "amd",
                "util_pct": field("GPU use (%)"),
                "mem_used_mib": used_b / MIB if used_b is not None else None,
                "mem_total_mib": total_b / MIB if total_b is not None else None,
                "temp_c": None,
                "power_w": None,
                "power_limit_w": None,
                # rocm-smi has no per-GPU pid table; see the class docstring on `engines`.
                "processes": [],
            })
        return out
