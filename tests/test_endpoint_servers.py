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


def test_ray_serve_routes_url_uses_origin():
    from llm_gateway.routers.backends import ray_serve_routes_url

    assert ray_serve_routes_url("http://10.0.0.1:8002/tts") == "http://10.0.0.1:8002/-/routes"
    assert ray_serve_routes_url("http://10.0.0.1:8002") == "http://10.0.0.1:8002/-/routes"


def test_ray_serve_apps_from_routes():
    from llm_gateway.routers.backends import ray_serve_apps

    routes = {"/tts": "kokoro", "/asr": "whisper", "/": "kokoro"}
    assert ray_serve_apps(routes, "http://h:8002") == ["kokoro", "whisper"]
    assert ray_serve_apps(routes, "http://h:8002/asr/") == ["whisper"]
    assert ray_serve_apps(routes, "http://h:8002/other") == ["kokoro", "whisper"]
    assert ray_serve_apps(["bad"], "http://h:8002") == []


async def test_sync_ray_serve_falls_back_to_routes(monkeypatch):
    import httpx

    from llm_gateway.models import BackendType
    from llm_gateway.routers import backends as b

    class Svc:
        updated = None

        async def get_backend(self, session, name):
            return type("B", (), {"base_url": "http://h:8002", "backend_type": BackendType.RAY_SERVE,
                                  "api_key": None, "models": []})()

        async def update_backend(self, session, name, data):
            Svc.updated = data

    class Sess:
        async def commit(self):
            pass

    def handler(req: httpx.Request):
        if req.url.path == "/v1/models":
            return httpx.Response(404)
        if req.url.path == "/-/routes":
            return httpx.Response(200, json={"/tts": "kokoro"})
        return httpx.Response(500)

    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler)))
    out = await b.sync_backend_models("Kokoro159", service=Svc(), session=Sess(), user=None)
    assert out["count"] == 1 and out["models"] == ["kokoro"] and Svc.updated == {"models": ["kokoro"]}


async def test_federation_ray_serve_falls_back_to_routes_quietly(caplog):
    import httpx

    from llm_gateway.models import BackendType
    from llm_gateway.services.federation_service import fetch_models_from_backend

    def handler(req):
        if req.url.path == "/-/routes":
            return httpx.Response(200, json={"/tts": "kokoro"})
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        assert await fetch_models_from_backend(c, "http://h:8002", BackendType.RAY_SERVE) == ["kokoro"]
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(404))) as c:
        with caplog.at_level("ERROR"):
            assert await fetch_models_from_backend(c, "http://h:8002", BackendType.RAY_SERVE) == []
        assert not [r for r in caplog.records if r.levelname == "ERROR"]
