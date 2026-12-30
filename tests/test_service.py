from functools import partial
import json
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient
from movie_metadata import llm_client, llm_provider
from movie_metadata.llm_budget import budget_database
from movie_metadata.ollama_profiles import Target
from routing import Key, Task, Step, Params, compile_routes, starter_config, origin
import service


@pytest.fixture
def config():
    cfg = starter_config()
    for provider in cfg.providers[:2]:
        base = origin(provider.endpoints[0].base_url)
        provider.keys = [Key(ref=k, project=k, name=k, origin=base) for k in ("one", "two")]
        for model in cfg.models:
            if model.endpoint in {ep.id for ep in provider.endpoints}:
                model.key_refs = ["one", "two"]
    return cfg


def bind(cfg):
    return compile_routes(
        cfg, {(p.id, k.ref): "private-" + p.id + k.ref for p in cfg.providers for k in p.keys}
    )


@pytest.fixture
def client(config, tmp_path, monkeypatch):
    db = tmp_path / "ledger.sqlite"
    store = SimpleNamespace(routes=bind(config))
    store.snapshot = lambda: (2, store.routes)
    monkeypatch.setenv("LLM_BUDGET_DB", str(db))
    monkeypatch.setattr(service.app.state, "store", store, raising=False)
    with budget_database(db), TestClient(service.app) as client:
        yield client


def test_catalog_and_decision_routes(client, monkeypatch):
    for path in ("config", "models", "tasks", "budgets"):
        reply = client.get("/v1/" + path)
        assert reply.status_code == 200 and "private-" not in reply.text and "https://" not in reply.text
    routes = client.get("/v1/config").json()["decision"]
    assert [r["api"] for r in routes] == ["decisions", "systemone"]
    monkeypatch.setattr(llm_client, "request", lambda op: client.get("/v1/" + op).json())
    assert llm_client.discover().tasks["decision"][0].parallelism == 2
    for op in ("plot", "preflight", "classify"):
        assert client.post("/v1/" + op, json={}).status_code == 404


def test_key_rotation_and_shared_usage_across_clients(client, monkeypatch):
    attempts = []

    def respond(url, headers, json, **kwargs):
        attempts.append(headers["Authorization"])
        assert url == "https://integrate.api.nvidia.com/v1/systemone"
        assert json["state"] == "film"
        if len(attempts) == 1:
            return httpx.Response(429, headers={"Retry-After": "60"})
        return httpx.Response(
            200, json={"answers": {"q": {"type": "noul", "noul": 0.46}}, "usage": {"total_tokens": 9}}
        )

    monkeypatch.setattr(llm_provider.requests, "post", respond)
    key = client.get("/v1/config").json()["decision"][1]["id"]
    response = client.post(
        "/v1/decisions", json={"id": key, "input_text": "film", "questions": {"q": {"type": "noul"}}}
    )
    assert response.json()["answers"]["q"]["noul"] == 0.46
    assert attempts == ["Bearer private-nvidiaone", "Bearer private-nvidiatwo"]
    assert any(r["tokens_minute"] == 9 for r in client.get("/v1/budgets").json()["budgets"])


def test_native_readiness_prefers_loaded_model_and_reuses_probe(client, config, monkeypatch):
    config.tasks[1].steps = config.tasks[2].steps
    config.options.preference = "fastest"
    client.app.state.store.routes = bind(config)
    seen = []

    async def ready(http, route, seconds):
        seen.append(route.id)
        return "empty" if not route.fallback else 0.1

    monkeypatch.setattr(service, "readiness", ready)
    chat = client.get("/v1/config").json()["chat"]
    for _ in range(2):
        assert client.get("/v1/chat/order").json()["first"] == chat[1]["id"]
    assert seen == [r["id"] for r in chat]


def test_chat_purpose_keeps_all_auto_fallbacks(client, config, monkeypatch):
    chat = config.tasks[1]
    for key in ("alternate", "another"):
        config.models.append(config.models[2].model_copy(update={"id": key, "model": "auto"}))
        chat.steps.append(Step(model_id=key))
    client.app.state.store.routes = bind(config)
    monkeypatch.setattr(service.zen_models, "fetch_free_models", lambda *a, **k: ["available"])
    attempts = []

    async def complete(body, settings, *, target):
        attempts.append(settings.model)
        return service.Response(status_code=200 if len(attempts) == 3 else 503)

    monkeypatch.setattr(service.chat_transport, "complete", complete)
    reply = client.post("/v1/chat/completions", json={"purpose":"chat","messages":[{"role":"user","content":"test"}]})
    assert reply.status_code == 200 and attempts == ["gemini-3.5-flash-lite","available","available"]


def test_unknown_and_unconfigured(client):
    body = {"model": "https://untrusted.test", "messages": [{"role": "user", "content": "text"}]}
    assert client.post("/v1/chat/completions", json=body).status_code == 404
    for field in ("base_url", "num_ctx", "timeout", "reasoning", "response_format"):
        reply = client.post("/v1/chat/completions", json=dict(body, **{field: "private-untrusted"}))
        assert reply.status_code == 422 and "private-untrusted" not in reply.text
    client.app.state.store.routes = None
    assert not client.get("/v1/tasks").json()["tasks"]
    assert client.post("/v1/chat/completions", json=body).status_code == 503


def test_output_budgets_are_independent_per_task_and_step(client, config, monkeypatch):
    tasks = {task.id: task for task in config.tasks}
    tasks["decision"].steps.append(Step(model_id="spark65"))
    tasks["decision"].params = Params(max_tokens=500, max_output_tokens=700)
    tasks["plot_local"].params = Params(max_tokens=200, max_output_tokens=300)
    tasks["plot_local"].steps[0].params = Params(max_tokens=40, max_output_tokens=80)
    client.app.state.store.routes = bind(config)
    routes = {task["id"]: task["steps"] for task in client.get("/v1/tasks").json()["tasks"]}
    assert routes["decision"][0]["max_tokens"] is None
    assert routes["regex"][0]["max_tokens"] is None
    sent = []

    async def complete(body, settings, *, target):
        sent.append(body["max_tokens"])
        return service.JSONResponse({"choices": []})

    monkeypatch.setattr(service.chat_transport, "complete", complete)
    for route, start, cap in [
        (routes["plot_local"][0], 40, 80),
        (routes["plot_local"][1], 200, 300),
        (routes["decision"][-1], 500, 700),
    ]:
        assert (route["max_tokens"], route["max_output_tokens"]) == (start, cap)
        body = dict(model=route["id"], messages=[{"role": "user", "content": "plot"}])
        assert client.post("/v1/chat/completions", json=body).status_code == 200
        assert client.post("/v1/chat/completions", json=dict(body, max_tokens=cap)).status_code == 200
        rejected = client.post("/v1/chat/completions", json=dict(body, max_tokens=cap + 1))
        assert rejected.status_code == 422 and rejected.json()["detail"]["limit"] == cap
    assert sent == [40, 80, 200, 300, 500, 700]


def test_custom_tasks_and_limits(client, config, monkeypatch):
    for name, ctx in [("a", 4096), ("b", 8192)]:
        config.tasks.append(
            Task(
                id=name,
                name=name,
                kind="chat",
                steps=[Step(model_id="qwen65")],
                params=Params(temperature=0.4, max_output_tokens=200, num_ctx=ctx),
            )
        )
    config.tasks.append(Task(id="verify", name="Verify", kind="decision", steps=[Step(model_id="primary")]))
    client.app.state.store.routes = bind(config)
    calls, warm = [], []

    def respond(request):
        calls.append(json.loads(request.content))
        return httpx.Response(200, json={"message": {"content": "ok"}, "done": True})

    monkeypatch.setattr(Target, "prepare", lambda target: warm.append(target.num_ctx))
    monkeypatch.setattr(
        httpx, "AsyncClient", partial(httpx.AsyncClient, transport=httpx.MockTransport(respond))
    )
    messages = [{"role": "user", "content": "original"}]
    for purpose, options in [("a", {}), ("b", {"temperature": 0, "max_tokens": 200})]:
        response = client.post(
            "/v1/chat/completions",
            json=dict(purpose=purpose, messages=messages, response_format={"type": "json_object"}, **options),
        )
        assert response.status_code == 200
    before = client.get("/v1/budgets").json()
    response = client.post("/v1/chat/completions", json=dict(purpose="a", messages=messages, max_tokens=201))
    assert response.status_code == 422 and response.json()["detail"] == {"field": "max_tokens", "limit": 200}
    assert before == client.get("/v1/budgets").json()
    assert warm == [4096, 8192]
    assert [c["options"]["num_ctx"] for c in calls] == warm
    assert [c["options"]["temperature"] for c in calls] == [0.4, 0]
    assert all(
        c["options"]["num_predict"] == 200 and c["messages"] == messages and c["format"] == "json"
        for c in calls
    )
    monkeypatch.setattr(
        llm_provider.requests,
        "post",
        lambda *a, **kw: httpx.Response(200, json={"answers": {"q": {"type": "noul", "noul": "unknown"}}}),
    )
    res = client.post(
        "/v1/decisions", json={"purpose": "verify", "input_text": "abc", "questions": {"q": {"type": "noul"}}}
    )
    assert res.json()["answers"]["q"]["noul"] == "unknown"


def test_in_flight_chat_keeps_old_revision(client, config, monkeypatch, tmp_path):
    import asyncio
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from config_store import Store, Apply

    store = Store(tmp_path / "config", tmp_path / "private")
    client.app.state.store = store
    for provider in config.providers[:2]:
        provider.keys.clear()
        provider.enabled = False
    for model in config.models:
        model.key_refs.clear()
    config.tasks[0].enabled = config.tasks[1].enabled = False
    store.apply(Apply(revision=0, config=config))
    entered, release = Event(), Event()

    async def complete(body, settings, *, target):
        if target.server == "host65":
            entered.set()
            assert await asyncio.to_thread(release.wait, 5)
        return service.Response(content=target.server)

    monkeypatch.setattr(service.chat_transport, "complete", complete)

    def ask():
        return client.post(
            "/v1/chat/completions",
            json={"purpose": "regex", "messages": [{"role": "user", "content": "test"}]},
        ).text

    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(ask)
        try:
            assert entered.wait(5)
            changed = config.model_copy(deep=True)
            changed.tasks[2].steps.reverse()
            store.apply(Apply(revision=1, config=changed))
            assert ask() == "host75"
        finally:
            release.set()
        assert first.result() == "host65"


def test_caller_plot_and_genre_across_real_gateway(client, monkeypatch):
    from movie_metadata import llm, llm_router
    from movie_metadata.llm_classification import _decision_assignments
    from movie_metadata.llm_client import ServiceError

    calls = []

    def request(op, payload=None):
        response = client.get("/v1/" + op) if payload is None else client.post("/v1/" + op, json=payload)
        if response.status_code != 200:
            raise ServiceError(response.status_code, "failed")
        return response.json()

    def typed(url, json, **kwargs):
        calls.append(json["model"])
        questions = json.get("questions", {})
        if "same_movie" in questions or "same_movie" in json.get("criteria", {}):
            return httpx.Response(503)
        return httpx.Response(
            200, json={"answers": {"dok": {"type": "noul", "noul": 0.46 if "google" in url else 0.89}}}
        )

    def native(req):
        body = json.loads(req.content)
        calls.append(req.url.host)
        if req.url.host.endswith(".75"):
            return httpx.Response(503)
        if len(body["messages"]) > 1:
            assert body["messages"][0]["content"] == llm._deep_prompt_for_model(body["model"])
        return httpx.Response(
            200, json={"done": True, "done_reason": "stop", "message": {"content": "Score: 0.87"}}
        )

    monkeypatch.setattr(llm_provider.requests, "post", typed)
    monkeypatch.setattr(Target, "prepare", lambda target: None)
    monkeypatch.setattr(
        httpx, "AsyncClient", partial(httpx.AsyncClient, transport=httpx.MockTransport(native))
    )
    monkeypatch.setattr(llm_client, "request", request)
    monkeypatch.setattr(llm_client, "enabled", lambda: True)
    monkeypatch.setattr(llm, "_remote_preflight", None)
    monkeypatch.setattr(llm, "SMART_COMPARE_CACHE", {})
    text = "A woman takes a train across the country to find her long lost brother."
    assert llm_router.compare_plots(text, text)[0] == 0.87
    assert (
        calls
        == ["gemini-decision-2"] * 2
        + ["nvidia/nemotron-3.5-decision-8b"] * 2
        + ["192.168.178.75", "192.168.178.65"] * 2
    )
    calls.clear()
    task = llm_router.ClassificationTask(
        name="GENRE",
        choices=["dok"],
        unknown="unknown",
        confidence_threshold=0.6,
        key=str,
        decision_text=lambda item: item[0],
        questions=lambda n: {"dok": {"type": "noul", "instructions": "documentary?"}},
        parse_decisions=lambda answers, n, threshold: _decision_assignments(answers, n, ["dok"], threshold),
        messages=lambda items: pytest.fail("unexpected chat"),
        parse_chat=lambda *_: {},
        make_result=lambda category, reason: category,
        category=str,
        load_cache=lambda *_: {},
        store_cache=lambda *_: None,
        cache_name="audit",
        paid_cache_name="paid",
    )
    result = llm_router.classify([("test",)], task, lambda _: None, remote_catalog=llm_client.discover())
    assert result == {"test": "dok"}
    assert calls == ["gemini-decision-2", "nvidia/nemotron-3.5-decision-8b"]
