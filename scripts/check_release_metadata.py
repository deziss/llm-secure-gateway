#!/usr/bin/env python3
"""Validate version parity across gateway, frontend, GPU agent, and README badge.

Exits 0 when all tracked versions match; exits 1 with a mismatch report otherwise.
"""
from __future__ import annotations

import json
import re
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _read_toml_version(path: Path) -> str:
    with path.open("rb") as fh:
        data = tomllib.load(fh)
    version = data.get("project", {}).get("version")
    if not isinstance(version, str) or not version.strip():
        raise ValueError(f"missing [project].version in {path.relative_to(ROOT)}")
    return version.strip()


def _read_package_json_version(path: Path) -> str:
    data = json.loads(path.read_text(encoding="utf-8"))
    version = data.get("version")
    if not isinstance(version, str) or not version.strip():
        raise ValueError(f"missing version in {path.relative_to(ROOT)}")
    return version.strip()


def _read_regex_version(path: Path, pattern: str, label: str) -> str:
    text = path.read_text(encoding="utf-8")
    match = re.search(pattern, text)
    if not match:
        raise ValueError(f"could not find {label} in {path.relative_to(ROOT)}")
    return match.group(1).strip()


def collect_versions() -> tuple[dict[str, str], list[str]]:
    checks = [
        ("pyproject.toml", lambda: _read_toml_version(ROOT / "pyproject.toml")),
        ("frontend/package.json", lambda: _read_package_json_version(ROOT / "frontend/package.json")),
        ("agent/pyproject.toml", lambda: _read_toml_version(ROOT / "agent/pyproject.toml")),
        (
            "agent/llm_gpu_agent/__init__.py",
            lambda: _read_regex_version(
                ROOT / "agent/llm_gpu_agent/__init__.py",
                r'(?m)^__version__\s*=\s*["\']([^"\']+)["\']',
                "__version__",
            ),
        ),
        (
            "src/llm_gateway/observability/__init__.py",
            lambda: _read_regex_version(
                ROOT / "src/llm_gateway/observability/__init__.py",
                r'(?m)^VERSION\s*=\s*["\']([^"\']+)["\']',
                "VERSION",
            ),
        ),
        (
            "README.md (version badge)",
            lambda: _read_regex_version(
                ROOT / "README.md",
                r"img\.shields\.io/badge/version-([0-9]+\.[0-9]+\.[0-9]+(?:--[A-Za-z0-9.]+)?)-[A-Za-z0-9]+\.svg",
                "version-X.Y.Z badge",
            ).replace("--", "-"),
        ),
    ]

    found: dict[str, str] = {}
    errors: list[str] = []
    for name, loader in checks:
        try:
            found[name] = loader()
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{name}: {exc}")
    return found, errors


def main() -> int:
    versions, errors = collect_versions()
    unique = sorted(set(versions.values()))

    for name, ver in versions.items():
        print(f"  {name}: {ver}")

    if errors:
        print("\nERROR: failed to read release metadata:", file=sys.stderr)
        for err in errors:
            print(f"  - {err}", file=sys.stderr)
        return 1

    if len(unique) != 1:
        canonical = versions.get("pyproject.toml") or unique[0]
        print(
            f"\nERROR: version mismatch detected ({len(unique)} distinct versions: {', '.join(unique)})",
            file=sys.stderr,
        )
        print(f"Expected all files to match pyproject.toml ({canonical}):", file=sys.stderr)
        for name, ver in versions.items():
            if ver != canonical:
                print(f"  - {name}: found {ver}, expected {canonical}", file=sys.stderr)
        return 1

    print(f"\nOK: all {len(versions)} release metadata versions match ({unique[0]}).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
