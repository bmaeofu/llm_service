import json

from fastapi.testclient import TestClient
import pytest
from movie_metadata.llm_budget import budget_database
from movie_metadata.ollama_slots import slot

import service


@pytest.fixture
def profiles(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from routing import starter_config, compile_routes, Key, origin

    cfg = starter_config()
    cfg.tasks[0].enabled = False
    cfg.tasks[4].enabled = True
    cfg.options.queue_timeout_seconds = 0
    cfg.tasks[2].params.num_ctx = 2048
    cfg.tasks[3].steps.pop()
    secrets = {}
    for i, provider in enumerate(cfg.providers):
        if i == 1:
            provider.enabled = False
            continue
        provider.keys = [Key(ref="a", name="A", origin=origin(provider.endpoints[0].base_url), project="a")]
        secrets[provider.id, "a"] = ["general-secret", "", "one-secret", "two-secret"][i]
    for model in cfg.models:
        if model.endpoint != "nemotron":
            model.key_refs = ["a"]
        if model.id == "qwen75":
            model.model = "coder-backup"
    db = tmp_path / "ledger.sqlite"
    monkeypatch.setenv("LLM_BUDGET_DB", str(db))
    routes = compile_routes(cfg, secrets)
    store = SimpleNamespace(snapshot=lambda: (1, routes), config=cfg, secrets=secrets)
    monkeypatch.setattr(service.app.state, "store", store, raising=False)
    with budget_database(db), TestClient(service.app) as client:
        yield client


def test_catalog_keeps_purposes_separate(profiles):
    response = profiles.get("/v1/config")
    assert "secret" not in response.text and "http://" not in response.text
    data = response.json()
    assert [r["id"] for r in data["regex"]] == ["regex"]
    assert data["regex"][0]["model"] == "qwen2.5-coder:3b"
    assert data["enabled"]
    assert [r["model"] for r in data["chat"]] == ["gemini-3.5-flash-lite"]
    assert profiles.get("/v1/models").json()["models"] == [
        {"name": "spark-x2.5-4b-ctx8k-temp0", "ollama": True}
    ]


@pytest.mark.parametrize(
    "purpose,expected",
    [
        (
            "regex",
            [
                ("host65", "qwen2.5-coder:3b", "one-secret", 2048),
                ("host75", "coder-backup", "two-secret", 2048),
            ],
        ),
        (
            "epg",
            [
                ("host75", "spark-x2.5-4b-ctx8k-temp0", "two-secret", None),
                ("host65", "qwen2.5-coder:3b", "one-secret", None),
            ],
        ),
    ],
)
def test_model_alias_and_explicit_purpose_fallback_then_recover(profiles, monkeypatch, purpose, expected):
    calls = []

    async def complete(body, settings, *, target):
        assert body["model"] == purpose
        calls.append((target.server, settings.model, settings.api_key, settings.num_ctx))
        return service.Response(status_code=503 if len(calls) == 1 else 200)

    monkeypatch.setattr(service.chat_transport, "complete", complete)
    for selector in ("model", "purpose"):
        result = profiles.post(
            "/v1/chat/completions",
            json={selector: purpose, "messages": [{"role": "user", "content": "classify"}]},
        )
        assert result.status_code == 200
    assert calls == expected + expected[:1]


def test_profile_busy_uses_other_server_without_waiting(profiles, monkeypatch):
    from movie_metadata.ollama_profiles import Target
    import httpx
    from functools import partial

    calls = []

    def reply(request):
        calls.append(
            (str(request.url), json.loads(request.content)["model"], request.headers["authorization"])
        )
        return httpx.Response(200, json={"message": {"content": "ok"}})

    monkeypatch.setattr(Target, "prepare", lambda self: None)
    monkeypatch.setattr(
        httpx, "AsyncClient", partial(httpx.AsyncClient, transport=httpx.MockTransport(reply))
    )
    body = {"model": "regex", "messages": [{"role": "user", "content": "title"}]}
    with slot("http://192.168.178.65:11434", "plot"):
        assert profiles.post("/v1/chat/completions", json=body).status_code == 200
    assert calls == [("http://192.168.178.75:11435/api/chat", "coder-backup", "Bearer two-secret")]


def test_no_cross_purpose_override_or_disabled_epg(profiles, monkeypatch):
    from routing import compile_routes

    store = profiles.app.state.store
    store.config.tasks[4].enabled = False
    routes = compile_routes(store.config, store.secrets)
    store.snapshot = lambda: (2, routes)
    assert not profiles.get("/v1/config").json()["enabled"]
    messages = [{"role": "user", "content": "x"}]
    for params, status in [
        ({"purpose": "epg"}, 404),
        ({"purpose": "plot"}, 404),
        ({"purpose": "regex", "model": "epg"}, 422),
        ({"model": "coder-backup"}, 404),
        ({"purpose": "regex", "base_url": "https://untrusted.invalid"}, 422),
    ]:
        response = profiles.post("/v1/chat/completions", json=dict(params, messages=messages))
        assert response.status_code == status
