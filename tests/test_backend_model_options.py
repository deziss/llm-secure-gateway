"""Per-model options on a model server (2.7.2): validation and round-trip through the admin API."""

import pytest
from fastapi import HTTPException

from llm_gateway.models import LLMBackend
from llm_gateway.routers.backends import _clean_model_options

CSRF = {"x-csrf-token": "test-csrf-token"}


def _rejects(raw, fragment: str):
    with pytest.raises(HTTPException) as exc:
        _clean_model_options(raw)
    assert exc.value.status_code == 422
    assert fragment in exc.value.detail


def test_clean_keeps_valid_options_and_drops_empty_entries():
    raw = {
        "qwen3-coder-next": {"text_only": True, "max_context": 262144, "context_fallback": " big-context "},
        "llama-small": {"text_only": False},           # default value, nothing to keep
        "mistral": {"max_context": None, "context_fallback": "  "},
        "gemma": None,
    }
    assert _clean_model_options(raw) == {
        "qwen3-coder-next": {"text_only": True, "max_context": 262144, "context_fallback": "big-context"},
    }
    assert _clean_model_options(None) == {}


def test_clean_rejects_bad_top_level_and_keys():
    _rejects(["not", "an", "object"], "must be an object keyed by model name")
    _rejects({"": {"text_only": True}}, "1-128 characters")
    _rejects({"x" * 129: {"text_only": True}}, "1-128 characters")
    _rejects({"m": "text_only"}, "must be an object")
    _rejects({"m": {"text_olny": True}}, "unknown key(s): text_olny")


def test_clean_rejects_bad_types_and_ranges():
    _rejects({"m": {"text_only": "yes"}}, "text_only must be a boolean")
    _rejects({"m": {"max_context": 255}}, "max_context must be an integer")
    _rejects({"m": {"max_context": 10_000_001}}, "max_context must be an integer")
    _rejects({"m": {"max_context": 8192.0}}, "max_context must be an integer")
    _rejects({"m": {"max_context": True}}, "max_context must be an integer")
    _rejects({"m": {"context_fallback": 7}}, "context_fallback must be a string")
    _rejects({"m": {"context_fallback": "f" * 129}}, "longer than 128")


def test_clean_rejects_self_fallback():
    _rejects({"qwen": {"context_fallback": "qwen"}}, "cannot be the model itself")
    _rejects({"qwen": {"context_fallback": " qwen "}}, "cannot be the model itself")


@pytest.mark.asyncio
async def test_create_backend_stores_and_returns_model_options(client, db_session):
    body = {
        "name": "opts-create",
        "base_url": "http://example.invalid:1234/v1",
        "backend_type": "vllm",
        "models": ["qwen3-coder-next", "big-context"],
        "model_options": {"qwen3-coder-next": {"text_only": True, "context_fallback": "big-context"}},
    }
    res = await client.post("/admin/backends", json=body, headers=CSRF)
    assert res.status_code == 200, res.text
    assert res.json()["model_options"] == {
        "qwen3-coder-next": {"text_only": True, "context_fallback": "big-context"},
    }


@pytest.mark.asyncio
async def test_create_backend_rejects_invalid_model_options(client, db_session):
    body = {
        "name": "opts-bad-create",
        "base_url": "http://example.invalid:1234/v1",
        "backend_type": "vllm",
        "models": ["m"],
        "model_options": {"m": {"max_contxt": 4096}},
    }
    res = await client.post("/admin/backends", json=body, headers=CSRF)
    assert res.status_code == 422, res.text
    assert "max_contxt" in res.text


@pytest.mark.asyncio
async def test_patch_model_options_round_trip_and_clear(client, db_session):
    db_session.add(LLMBackend(name="opts-srv", base_url="http://example.invalid:1/v1",
                              backend_type="vllm", models=["a", "b"]))
    await db_session.commit()

    res = await client.patch(
        "/admin/backends/opts-srv",
        json={"model_options": {"a": {"max_context": 32768, "context_fallback": "b"}}},
        headers=CSRF,
    )
    assert res.status_code == 200, res.text
    assert res.json()["model_options"] == {"a": {"max_context": 32768, "context_fallback": "b"}}

    got = await client.get("/admin/backends/opts-srv", headers=CSRF)
    if got.status_code == 200:
        assert got.json()["model_options"] == {"a": {"max_context": 32768, "context_fallback": "b"}}

    cleared = await client.patch("/admin/backends/opts-srv", json={"model_options": None}, headers=CSRF)
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["model_options"] == {}


@pytest.mark.asyncio
async def test_patch_model_options_rejects_bad_values_without_writing(client, db_session):
    db_session.add(LLMBackend(name="opts-srv-2", base_url="http://example.invalid:2/v1",
                              backend_type="vllm", models=["a"],
                              model_options={"a": {"text_only": True}}))
    await db_session.commit()

    for bad in (
        {"a": {"text_only": 1}},
        {"a": {"unknown": 1}},
        {"a": {"max_context": 10}},
        {"a": {"context_fallback": "a"}},
    ):
        res = await client.patch("/admin/backends/opts-srv-2", json={"model_options": bad}, headers=CSRF)
        assert res.status_code == 422, (bad, res.text)

    got = await client.patch("/admin/backends/opts-srv-2", json={"base_url": "http://example.invalid:2/v1"}, headers=CSRF)
    assert got.json()["model_options"] == {"a": {"text_only": True}}
