"""Servers whose base URL is an endpoint (Ray Serve app at /tts)."""
from llm_gateway.routers.backends import _probe_urls


def test_probe_urls_include_endpoint_and_origin():
    urls = [u for _, u in _probe_urls("http://10.0.0.1:8002/tts")]
    assert urls[:4] == ["http://10.0.0.1:8002/tts/api/tags", "http://10.0.0.1:8002/tts/v1/models",
                        "http://10.0.0.1:8002/tts/health", "http://10.0.0.1:8002/tts/"]
    assert "http://10.0.0.1:8002/tts" in urls
    assert "http://10.0.0.1:8002/-/healthz" in urls and "http://10.0.0.1:8002/health" in urls


def test_probe_urls_plain_base_unchanged():
    urls = [u for _, u in _probe_urls("http://10.0.0.1:8000")]
    assert urls == ["http://10.0.0.1:8000/api/tags", "http://10.0.0.1:8000/v1/models",
                    "http://10.0.0.1:8000/health", "http://10.0.0.1:8000/"]
