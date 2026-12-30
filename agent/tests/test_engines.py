"""Engine discovery contracts: classification, grouping, record shape, probing, budgets, cache.

Every fake (process table, listen sockets, HTTP transport, clock) is injected, so no test
touches real processes, real sockets or wall-clock sleeps.
"""
import json
import threading
import urllib.error
import urllib.request
from types import SimpleNamespace

import pytest

from llm_gpu_agent import app, engines
from llm_gpu_agent.engines import Discovery, Prober, classify_proc, is_loopback

PROC_ROOT = "/nonexistent-for-engines-tests"  # keeps process_identity() off the real /proc
VLLM_URL, OLLAMA_URL = "http://127.0.0.1:8000", "http://127.0.0.1:11434"
OPENAI_BODY = {"data": [{"id": "qwen3-30b-fp8"}, {"id": "alias-one"}]}
TAGS_BODY = {"models": [{"name": "qwen3:8b"}, {"name": "llama3:latest"}]}
RECORD_KEYS = {"kind", "name", "pids", "ports", "urls", "models", "model_source", "runtime",
                "metrics_path", "deploy_flags"}
VLLM_SERVER = {20: (["/usr/local/bin/vllm", "serve", "/models/qwen3"], 1, [8000])}


class Clock:
    """Fake monotonic clock; `step` advances it on every read so a budget can expire on schedule."""

    def __init__(self, t=1000.0, step=0.0):
        self.t, self.step, self.advance = t, step, lambda dt: setattr(self, "t", self.t + dt)

    def __call__(self):
        self.t += self.step
        return self.t


class FakeProc:
    """psutil.Process stand-in: argv, parent, name and this pid's own listen sockets."""

    def __init__(self, pid, argv, ppid=1, ports=()):
        self.pid, self._argv, self._ppid, self._ports = pid, list(argv), ppid, list(ports)

    def cmdline(self):
        return list(self._argv)

    def ppid(self):
        return self._ppid

    def name(self):
        return "proc"

    def net_connections(self, kind="inet"):
        conns = [SimpleNamespace(status="LISTEN", raddr="", laddr=SimpleNamespace(ip="0.0.0.0", port=p))
                 for p in self._ports]
        # an established peer must never be mistaken for a listener
        conns.append(SimpleNamespace(status="ESTABLISHED", raddr=SimpleNamespace(port=443),
                                     laddr=SimpleNamespace(ip="10.0.0.2", port=9999)))
        return conns


def build(table):
    """{pid: (argv, ppid, ports)} -> (proc_iter, lookup) as Discovery expects them."""
    rows = {pid: FakeProc(pid, argv, ppid, ports) for pid, (argv, ppid, ports) in table.items()}

    def proc_iter(max_pids=engines.MAX_WALK_PIDS):
        return [(pid, p.cmdline(), p.ppid()) for pid, p in sorted(rows.items())][:max_pids]

    def lookup(pid):
        if pid not in rows:
            raise engines.psutil.NoSuchProcess(pid)
        return rows[pid]

    return proc_iter, lookup


class Http:
    """Fake probe transport: canned body per exact URL, everything else stays silent."""

    def __init__(self, bodies=None, error=None):
        self.bodies, self.error, self.urls = bodies or {}, error, []

    def __call__(self, url, timeout):
        self.urls.append(url)
        if self.error is not None:
            raise self.error
        body = self.bodies.get(url)
        return json.dumps(body).encode() if body is not None else b""


class StubProber:
    """Prober stand-in that records every (kind, url) it was asked about."""

    def __init__(self, answers=None):
        self.answers, self.calls = answers or {}, []

    def fetch(self, kind, url):
        self.calls.append((kind, url))
        models = list(self.answers.get(url) or [])
        return models, bool(models)

def discovery(table, bodies=None, clock=None, urlopen_error=None, prober=None, **kw):
    clock = clock or Clock()
    proc_iter, lookup = build(table)
    kw.setdefault("budget_ms", 5000.0)
    return Discovery(proc_iter=proc_iter, lookup=lookup, proc_root=PROC_ROOT, clock=clock,
                     prober=prober or Prober(urlopen=Http(bodies, urlopen_error), clock=clock), **kw)


def grouped(table):
    """Runs Discovery._group on a fake pid table and returns the groups it built."""
    proc_iter, _ = build(table)
    ppids, argvs = {}, {}
    for pid, argv, ppid in proc_iter():
        ppids[pid], argvs[pid] = ppid, argv
    return Discovery(proc_iter=proc_iter, proc_root=PROC_ROOT, clock=Clock())._group(ppids, argvs)


@pytest.mark.parametrize("argv,expected", [
    (["ollama", "serve"], (None, "ollama")),
    (["/usr/bin/ollama", "serve"], (None, "ollama")),
    (["/usr/local/bin/ollama_llama_server", "--model", "sha256-a"], (None, "ollama")),
    (["/usr/local/bin/vllm", "serve", "/models/qwen3"], (None, "vllm")),
    (["VLLM::EngineCore"], (None, "vllm")),
    (["python", "-m", "vllm.entrypoints.openai.api_server", "--model", "x"], (None, "vllm")),
    (["ray::VLLMHttpServer.launch_server"], ("ray", "vllm")),
    (["/usr/local/bin/ray", "start", "--head"], ("ray", "ray")),
    (["default_worker.py"], ("ray", "ray")),
    (["text-generation-launcher", "--model-id", "meta-llama/Llama-3"], (None, "tgi")),
    (["trtllm-serve", "x"], (None, "trtllm")),
    (["llama-server", "-m", "qwen2.5-7b-instruct-q4_k_m.gguf"], (None, "llamacpp")),
    (["/usr/bin/llama-server", "-m", "/models/x-Q4_K_M.gguf"], (None, "llamacpp")),
    (["node", "/app/server.js"], (None, None)), (["/usr/sbin/sshd", "-D"], (None, None)),
    (["nginx"], (None, None)), (["/sbin/init"], (None, None)),
    (["java", "-jar", "/app/app.jar"], (None, None)), ([], (None, None)), (None, (None, None)),
])
def test_classify_proc_returns_the_exact_runtime_and_kind(argv, expected):
    """Locks classify_proc's (runtime, kind) tuple for every engine form the agent must see."""
    assert classify_proc(argv) == expected


def test_group_folds_the_engine_worker_into_its_server():
    """Locks one-record-per-server: ollama runner, vLLM EngineCore and ray worker join the parent."""
    ollama = grouped({10: (["ollama", "serve"], 1, []),
                      11: (["/usr/local/bin/ollama_llama_server", "--model", "x"], 10, [])})
    assert list(ollama) == [10] and ollama[10]["pids"] == [10, 11]
    vllm = grouped({20: (["/usr/local/bin/vllm", "serve", "M"], 1, []), 21: (["VLLM::EngineCore"], 20, [])})
    assert list(vllm) == [20] and vllm[20]["pids"] == [20, 21]
    ray = grouped({30: (["/usr/local/bin/ray", "start", "--head"], 1, []), 31: (["default_worker.py"], 30, [])})
    assert list(ray) == [30] and ray[30]["pids"] == [30, 31] and ray[30]["runtime"] == "ray"
    # _group_kind prefers a concrete engine over the "ray" container
    assert Discovery._group_kind({"kinds": ["ray", "vllm"]}) == "vllm"
    assert Discovery._group_kind({"kinds": ["ray"]}) == "ray" and Discovery._group_kind({"kinds": []}) is None


def test_entry_key_set_model_source_and_caps():
    """Locks the record contract: gateway key set, api/cmdline-only model_source, size caps."""
    rec = engines._entry("vllm", [1], [8000], ["m"], "api", None)
    assert set(rec) == RECORD_KEYS
    assert rec["name"] == "vllm-8000" and rec["urls"] == ["http://127.0.0.1:8000"] and rec["metrics_path"] == "/metrics"
    assert engines._entry("brand-new", [], [], [], None, None)["kind"] == "openai-compatible"
    assert engines._entry("vllm", [1], [8000], ["m"], "cmdline", None)["model_source"] == "cmdline"
    assert engines._entry("vllm", [1], [8000], [], "cmdline", None)["model_source"] is None
    assert engines._entry("vllm", [1], [8000], ["m"], "guessed", None)["model_source"] is None
    assert rec["deploy_flags"] is None  # an unset deployment option is unknown, not "off"
    assert engines._entry("vllm", [1], [8000], ["m"], "api", None,
                          {"speculative_decoding": True})["deploy_flags"] == {"speculative_decoding": True}
    big = engines._entry("vllm", list(range(1, 200)), list(range(1000, 1200)),
                         [f"m{i}" for i in range(200)], "api", None)
    assert len(big["pids"]) == engines.MAX_PIDS and len(big["models"]) == engines.MAX_MODELS
    assert len(big["ports"]) == engines.MAX_PORTS == len(big["urls"])


def test_discover_record_uses_api_models_when_the_probe_answers():
    """Locks the discover() happy path: api models, loopback urls and the full key set."""
    d = discovery(VLLM_SERVER, bodies={VLLM_URL + "/v1/models": OPENAI_BODY})
    found, error = d.discover()
    assert error is None and len(found) == 1
    assert found[0] == {"kind": "vllm", "name": "vllm-8000", "pids": [20], "ports": [8000], "urls": [VLLM_URL],
                        "models": ["qwen3-30b-fp8", "alias-one"], "model_source": "api",
                        "runtime": None, "metrics_path": "/metrics", "deploy_flags": None}


def test_discover_model_source_falls_back_cmdline_then_none():
    """Locks model sources end-to-end: api wins, then argv names, then None — never a guess."""
    found, _ = discovery(VLLM_SERVER).discover()  # silent listener, model in argv
    assert [e["model_source"] for e in found] == ["cmdline"] and found[0]["models"] == ["qwen3"]
    found, _ = discovery({20: (["/usr/local/bin/vllm", "serve"], 1, [8000])}).discover()
    assert len(found) == 1 and found[0]["models"] == [] and found[0]["model_source"] is None


def test_discover_groups_ollama_and_parses_its_api_tags_list():
    """Locks end-to-end Ollama: server+runner grouped, /api/tags parsed, /api/ps metrics path."""
    d = discovery({10: (["ollama", "serve"], 1, [11434]),
                   11: (["/usr/local/bin/ollama_llama_server", "--model", "x"], 10, [])},
                  bodies={OLLAMA_URL + "/api/tags": TAGS_BODY})
    found, _ = d.discover()
    assert len(found) == 1
    assert found[0]["kind"] == "ollama" and found[0]["pids"] == [10, 11]
    assert found[0]["models"] == ["qwen3:8b", "llama3:latest"]
    assert found[0]["model_source"] == "api" and found[0]["metrics_path"] == "/api/ps"


def test_discover_keeps_one_ray_group_reporting_the_inner_engine():
    """Locks Ray attribution: one record, runtime ray, kind of the engine inside the actor."""
    d = discovery({40: (["/usr/local/bin/ray", "start", "--head"], 1, [8000]),
                   41: (["ray::VLLMHttpServer.launch_server"], 40, [])},
                  bodies={VLLM_URL + "/v1/models": OPENAI_BODY})
    found, _ = d.discover()
    assert len(found) == 1
    assert found[0]["kind"] == "vllm" and found[0]["runtime"] == "ray" and found[0]["pids"] == [40, 41]


def test_prober_never_dials_a_non_loopback_url():
    """Locks loopback-only probing: a remote url produces zero requests and answered=False."""
    http = Http({"http://10.1.2.3:8000/v1/models": OPENAI_BODY})
    models, answered = Prober(urlopen=http, clock=Clock()).fetch("vllm", "http://10.1.2.3:8000")
    assert http.urls == [] and (models, answered) == ([], False)
    assert is_loopback("http://localhost:11434") and not is_loopback("http://169.254.1.1:8000")


def test_every_url_a_discovery_run_probes_is_loopback():
    """Locks url construction and per-kind paths: only 127.0.0.1 targets, /v1/models vs /api/tags."""
    http = Http({VLLM_URL + "/v1/models": OPENAI_BODY, OLLAMA_URL + "/api/tags": TAGS_BODY})
    p = Prober(urlopen=http, clock=Clock())
    assert p.fetch("vllm", VLLM_URL) == (["qwen3-30b-fp8", "alias-one"], True)  # OpenAI-style body
    assert p.fetch("ollama", OLLAMA_URL) == (["qwen3:8b", "llama3:latest"], True)  # ollama body
    assert http.urls == [VLLM_URL + "/v1/models", OLLAMA_URL + "/api/tags"]
    http.urls.clear()
    discovery(VLLM_SERVER, prober=p).discover()
    assert http.urls and all(u.startswith("http://127.0.0.1:") for u in http.urls)


def test_well_known_port_alone_is_not_an_engine_without_a_model_list():
    """Locks _port_fallback: an inferred port becomes an engine only if it names models back."""
    budget = lambda: engines._Budget(1e9, Clock(), engines.MAX_PROBES_PER_REFRESH)
    assert discovery({})._port_fallback(set(), budget()) == []  # nothing answers -> no engine
    answering = discovery({}, bodies={VLLM_URL + "/v1/models": OPENAI_BODY})
    found = answering._port_fallback(set(), budget())
    assert len(found) == 1 and found[0]["kind"] == "openai-compatible"
    assert found[0]["models"] == ["qwen3-30b-fp8", "alias-one"]
    assert found[0]["model_source"] == "api" and found[0]["pids"] == []
    assert answering._port_fallback({8000}, budget()) == []  # a port a group owns is not re-inferred


def test_budget_expires_and_no_failure_escapes_discover_or_snapshot():
    """Locks the budget + never-raises: expired run says "timeout"; OSErrors/raising walk are caught."""
    stub = StubProber()
    d = discovery({20: (["/usr/local/bin/vllm", "serve"], 1, [8000])}, prober=stub,
                  clock=Clock(step=0.05), budget_ms=1.0)
    assert d.discover() == ([], "timeout") and stub.calls == []
    d = discovery(VLLM_SERVER, urlopen_error=OSError("connection refused"))
    engines_list, error = d.snapshot()
    assert error is None and engines_list[0]["model_source"] == "cmdline"  # probe loss is data

    def broken_walk(max_pids=engines.MAX_WALK_PIDS):
        raise RuntimeError("procfs exploded")

    d2 = Discovery(proc_iter=broken_walk, lookup=build({})[1], proc_root=PROC_ROOT, clock=Clock(), budget_ms=5000.0)
    assert d2.snapshot() == ([], "RuntimeError") and d2.discover() == ([], "RuntimeError")


def test_snapshot_returns_copies_and_is_not_reprobed_before_its_interval():
    """Locks refresh caching + isolation: one interval means one probe; callers cannot corrupt the cache."""
    stub, clock = StubProber({VLLM_URL: ["m"]}), Clock()
    d = discovery(VLLM_SERVER, prober=stub, clock=clock, interval=60.0)

    def probes():  # only this engine's own port counts: a refresh also tries well-known ports
        return [c for c in stub.calls if c == ("vllm", VLLM_URL)]

    first, _ = d.snapshot()
    assert probes() == [("vllm", VLLM_URL)]
    first.append({"kind": "bogus"}), first[0].update(kind="hacked")  # mangle the caller's copy
    clock.advance(59.0)
    second, _ = d.snapshot()
    assert len(probes()) == 1  # cached: no new probe for this engine
    assert len(second) == 1 and second[0]["kind"] == "vllm"  # isolation: internal state survived
    clock.advance(2.0)
    d.snapshot()
    assert len(probes()) == 2


def test_prober_cache_honours_hit_and_miss_ttls():
    """Locks prober caching: hits live hit_ttl, a silent port is retried only after miss_ttl."""
    for bodies, ttl in ((OPENAI_BODY, 60.0), (None, 15.0)):  # answered entry vs silent port
        clock, http = Clock(), Http({VLLM_URL + "/v1/models": bodies} if bodies else {})
        p = Prober(urlopen=http, clock=clock, hit_ttl=60.0, miss_ttl=ttl)
        answered = p.fetch("vllm", VLLM_URL)[1]
        assert answered is bool(bodies)
        clock.advance(ttl - 1.0)
        p.fetch("vllm", VLLM_URL)
        assert len(http.urls) == 1  # still inside the ttl for this answer type
        clock.advance(2.0)
        p.fetch("vllm", VLLM_URL)
        assert len(http.urls) == 2


class StubGpus:
    """GPU collector stand-in: one gpu with the given pids, no NVML needed."""

    def __init__(self, pids):
        self._pids = pids

    def sample(self):
        procs = [{"pid": p, "used_mib": 512.0} for p in self._pids]
        return [{"index": 0, "vendor": "nvidia", "util_pct": 10.0, "processes": procs}]


class StubEngines:
    """Discovery-shaped stub that records which methods the payload path touched."""

    def __init__(self, engines_value=None, error=None, raises=None):
        self.engines_value, self.error, self.raises = engines_value or [], error, raises
        self.touched = []

    def snapshot(self):
        self.touched.append("snapshot")
        if self.raises:
            raise self.raises
        return list(self.engines_value), self.error

    def __getattr__(self, name):  # refresh/discover: record the touch, no discovery work
        self.touched.append(name)
        return lambda *a, **k: True


def test_collect_once_stamps_engines_and_model_hints_on_gpu_processes():
    """Locks the payload block: engines/engines_error keys plus per-process engine attribution."""
    table = {77: (["/usr/local/bin/vllm", "serve", "--model", "Qwen/Qwen2.5-7B",
                   "--served-model-name", "q3"], 1, [])}
    _, lookup = build(table)
    stub = StubEngines([{"kind": "vllm", "name": "vllm-8000", "pids": [77], "models": ["q3"]}])
    doc = app.collect_once(StubGpus([77]), None, "gpu-a", lookup=lookup, proc_root=PROC_ROOT, engines=stub)
    assert doc["engines"] == stub.engines_value and doc["engines_error"] is None
    p = doc["gpus"][0]["processes"][0]
    assert p["engine"] == "vllm" and p["model_hints"] == ["q3", "Qwen/Qwen2.5-7B"]
    assert stub.touched == ["snapshot"]  # the request path reads the cache, it never refreshes


def test_collect_once_with_engines_none_does_no_discovery_at_all():
    """Locks the disabled path: engines=None must not touch a Discovery, list or stub."""
    stub = StubEngines([{"kind": "vllm", "pids": [77]}])
    doc = app.collect_once(StubGpus([77]), None, "gpu-a", lookup=build({})[1], proc_root=PROC_ROOT, engines=None)
    assert stub.touched == [] and doc["engines"] == [] and doc["engines_error"] is None
    assert doc["gpus"][0]["processes"][0]["engine"] is None


def test_collect_once_survives_a_broken_engine_source():
    """Locks degraded mode: a raising engine source costs the engines block, not the GPU data."""
    broken = StubEngines(raises=RuntimeError("boom"))
    doc = app.collect_once(StubGpus([77]), None, "gpu-a", lookup=build({})[1], proc_root=PROC_ROOT, engines=broken)
    assert doc["engines"] == [] and doc["engines_error"] == "RuntimeError"
    assert doc["gpus"][0]["processes"][0]["pid"] == 77


def test_readyz_is_200_for_a_fresh_sample_and_503_once_it_ages_out(monkeypatch):
    """Locks readiness: 200 while the last sample is younger than READY_FACTOR x interval."""
    now = [1000.0]
    monkeypatch.setattr(app, "time", SimpleNamespace(monotonic=lambda: now[0]))
    state = app.AgentState("tok", "gpu-a", poll_interval=2.0)
    state.set({"host": "gpu-a", "gpus": []})
    srv = app.make_server("127.0.0.1", 0, state)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{srv.server_address[1]}/readyz"

    def status():
        try:
            with urllib.request.urlopen(url, timeout=5) as response:
                return response.status
        except urllib.error.HTTPError as exc:
            return exc.code

    try:
        assert app.AgentState("tok", "b", poll_interval=2.0).readiness()[0] is False  # no sample
        assert status() == 200
        now[0] += 2.0 * app.READY_FACTOR  # now older than the readiness window
        assert status() == 503
    finally:
        srv.shutdown()
        srv.server_close()


def test_discover_reports_deploy_flags_for_vllm_only():
    """Locks deployment-efficiency surfacing: vLLM command lines become deploy_flags, and a
    vLLM launched without them says nothing (None), never a fabricated default."""
    off = ["/usr/local/bin/vllm", "serve", "/models/qwen3", "--no-enable-prefix-caching",
           "--speculative-config", '{"method":"eagle","num_speculative_tokens":4}']
    found, _ = discovery({20: (off, 1, [8000])}).discover()
    assert found[0]["deploy_flags"] == {"enable_prefix_caching": False, "speculative_decoding": True}
    # a worker in the same group that restates the flag positively cannot outvote the server:
    # the last explicit statement in the group wins, and both pids stay in one record.
    found, _ = discovery({20: (off, 1, [8000]), 21: (["VLLM::EngineCore"], 20, [])}).discover()
    assert len(found) == 1 and found[0]["deploy_flags"]["enable_prefix_caching"] is False
    plain, _ = discovery(VLLM_SERVER).discover()
    assert plain[0]["deploy_flags"] is None
    ollama, _ = discovery({10: (["ollama", "serve", "--enable-prefix-caching"], 1, [11434])},
                          bodies={OLLAMA_URL + "/api/tags": TAGS_BODY}).discover()
    assert ollama[0]["kind"] == "ollama" and ollama[0]["deploy_flags"] is None


# ----------------------------------------------------- new engines (lmdeploy, xinference, ...) ----
@pytest.mark.parametrize("argv,expected", [
    (["lmdeploy", "serve", "api_server", "/models/qwen"], (None, "lmdeploy")),
    (["python", "-m", "lmdeploy.serve.openai.api_server", "x"], (None, "lmdeploy")),
    (["/usr/bin/lmdeploy", "serve", "api_server", "m"], (None, "lmdeploy")),
    (["xinference-local", "-H", "0.0.0.0"], (None, "xinference")),
    (["xinference-supervisor", "-p", "9997"], (None, "xinference")),
    (["xinference-worker", "-e", "http://x"], (None, "xinference")),
    (["local-ai", "run", "--models-path", "/models"], (None, "localai")),
    (["/usr/bin/localai", "--address", ":8080"], (None, "localai")),
    (["/opt/tritonserver/bin/tritonserver", "--model-repository=/models"], (None, "triton")),
    (["trtllm-serve", "x"], (None, "trtllm")),  # TRTLLM keeps its own rule, not triton's
    # Ray Serve: runtime ray, kind ray (the existing RAY behaviour), no new kind
    (["serve", "run", "app:graph"], ("ray", "ray")),
    (["serve", "deploy", "config.yaml"], ("ray", "ray")),
    (["ray::ServeController"], ("ray", "ray")),
    (["ray::ProxyActor"], ("ray", "ray")),
    (["ray::HTTPProxyActor"], ("ray", "ray")),
    (["ray::ServeReplica:app:VLLMDeployment"], ("ray", "vllm")),
    # a bare "serve" argument is not a Ray Serve command line
    (["myapp", "serve", "--port", "8080"], (None, None)),
])
def test_new_engine_rules_and_ray_serve_names(argv, expected):
    assert classify_proc(argv) == expected


def test_kinds_and_metrics_paths_cover_the_new_engines():
    for kind in (engines.LMDEPLOY, engines.XINFERENCE, engines.LOCALAI, engines.TRITON):
        assert kind in engines.KINDS
        assert engines._METRICS_PATH[kind] == "/metrics"


def test_port_table_fixes_lmdeploy_and_sglang_defaults():
    assert engines._PORT_KINDS[23333] == engines.LMDEPLOY  # lmdeploy api_server, not sglang
    assert engines._PORT_KINDS[30000] == engines.SGLANG    # sglang's documented default
    assert engines._PORT_KINDS[9997] == engines.XINFERENCE
    assert engines._PORT_KINDS[8002] == engines.TRITON     # triton metrics


def test_bare_triton_metrics_listener_never_becomes_an_engine():
    """8002 is a metrics port, not an API: with no tritonserver process and no model list it stays hidden."""
    found, _ = discovery({60: (["sleep", "100"], 1, [8002])}).discover()
    assert found == []


def test_lmdeploy_serve_is_lmdeploy_and_reports_its_api_models():
    """`lmdeploy serve api_server` carries the bare token api_server, which vLLM also claims;
    the LMDeploy rule must win and the models come from its /v1/models."""
    url = "http://127.0.0.1:23333"
    d = discovery({70: (["lmdeploy", "serve", "api_server", "/models/qwen"], 1, [23333])},
                  bodies={url + "/v1/models": OPENAI_BODY})
    found, _ = d.discover()
    assert found[0]["kind"] == "lmdeploy" and found[0]["name"] == "lmdeploy-23333"
    assert found[0]["models"] == ["qwen3-30b-fp8", "alias-one"] and found[0]["model_source"] == "api"


def test_xinference_port_is_probed_as_openai_compatible_models():
    """A bare listener on 9997 is only an engine when it names its models (require_api)."""
    url = "http://127.0.0.1:9997"
    found, _ = discovery({}, bodies={url + "/v1/models": OPENAI_BODY}).discover()
    assert [e["kind"] for e in found] == [engines.XINFERENCE] and found[0]["model_source"] == "api"
    silent, _ = discovery({}).discover()
    assert silent == []


def test_ray_serve_proxy_models_come_from_the_serve_v1_models_endpoint():
    """Ray Serve actors are attributed to the models their proxy advertises on /v1/models."""
    d = discovery({50: (["serve", "run", "app:graph"], 1, [8000]),
                   51: (["ray::ServeController"], 50, []),
                   52: (["ray::ProxyActor"], 50, [])},
                  bodies={"http://127.0.0.1:8000/v1/models": OPENAI_BODY})
    found, _ = d.discover()
    assert len(found) == 1
    assert found[0]["kind"] == "ray" and found[0]["runtime"] == "ray"
    assert found[0]["pids"] == [50, 51, 52]
    assert found[0]["models"] == ["qwen3-30b-fp8", "alias-one"] and found[0]["model_source"] == "api"


def test_ray_serve_replica_extracts_app_and_deployment_without_ports():
    d = discovery({60: (["ray::ServeReplica:kokoro:KokoroTTS"], 1, [])})
    found, _ = d.discover()
    assert len(found) == 1
    assert found[0]["kind"] == "ray" and found[0]["runtime"] == "ray"
    assert found[0]["models"] == ["kokoro", "KokoroTTS"]
    assert found[0]["model_source"] == "cmdline"


def test_ray_serve_replicas_group_by_deployment_even_under_shared_raylet():
    d = discovery({
        10: (["raylet"], 1, []),
        20: (["ray::VLLMHttpServer", "--model", "llama-3"], 10, [8000]),
        31: (["ray::ServeReplica:kokoro:KokoroTTS"], 10, []),
        32: (["ray::ServeReplica:kokoro:KokoroTTS"], 10, []),
        33: (["ray::ServeReplica:kokoro:KokoroTTS"], 10, []),
    }, bodies={"http://127.0.0.1:8000/v1/models": {"data": [{"id": "llama-3"}]}})
    found, _ = d.discover()
    by_kind = {e["kind"]: e for e in found}
    assert by_kind["vllm"]["models"] == ["llama-3"]
    assert by_kind["ray"]["pids"] == [31, 32, 33]
    assert by_kind["ray"]["models"] == ["kokoro", "KokoroTTS"]


def test_tgi_probe_falls_back_to_info_when_v1_models_unavailable():
    d = discovery(
        {70: (["text-generation-launcher", "--port", "9000"], 1, [9000])},
        bodies={"http://127.0.0.1:9000/info": {"model_id": "meta-llama/Llama-3.1-8B-Instruct"}},
    )
    found, _ = d.discover()
    assert len(found) == 1
    assert found[0]["kind"] == "tgi"
    assert found[0]["models"] == ["meta-llama/Llama-3.1-8B-Instruct"]
    assert found[0]["model_source"] == "api"


def test_is_loopback_rejects_127_prefix_hostname():
    assert engines.is_loopback("http://127.0.0.1:8000") is True
    assert engines.is_loopback("http://localhost:8000") is True
    assert engines.is_loopback("http://[::1]:8000") is True
    assert engines.is_loopback("http://127.evil.com:8000") is False
