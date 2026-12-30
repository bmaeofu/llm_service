import pytest
from routing import (
    RoutingConfig,
    starter_config,
    compile_routes,
    chat_payload,
    ParameterError,
    Params,
    Key,
    origin,
)


def local_config():
    cfg = starter_config()
    for provider in cfg.providers[:2]:
        provider.enabled = False
    for task in cfg.tasks[:2]:
        task.enabled = False
    return cfg


def test_first_run_requires_explicit_activation():
    with pytest.raises(ValueError):
        compile_routes(starter_config(), {})
    cfg = local_config()
    routes = compile_routes(cfg, {})
    assert [r.endpoint.id for r in routes.tasks["regex"]] == ["host65", "host75"]
    assert [r.endpoint.id for r in routes.tasks["plot_local"]] == ["host75", "host65"]
    assert "epg" not in routes.tasks
    assert routes.tasks["regex"][0].params.num_ctx is None
    assert routes.tasks["regex"][0].params.reasoning == "none"


def test_plot_without_task_budget_inherits_only_model_settings():
    cfg = local_config()
    spark = next(model for model in cfg.models if model.id == "spark65")
    spark.max_tokens = 250
    spark.max_output_tokens = 400
    a, b = compile_routes(cfg, {}).tasks["plot_local"]
    assert (a.params.max_tokens, a.params.max_output_tokens) == (None, None)
    assert (b.params.max_tokens, b.params.max_output_tokens) == (250, 400)


def test_step_and_task_overrides_keep_zero():
    cfg = local_config()
    task = cfg.tasks[2]
    task.params = Params(num_ctx=4096, temperature=0.4, max_output_tokens=200)
    task.steps[0].params = Params(temperature=0, num_ctx=8192)
    a, b = compile_routes(cfg, {}).tasks["regex"]
    assert (a.params.temperature, a.params.num_ctx, a.params.max_tokens) == (0, 8192, 200)
    assert (b.params.temperature, b.params.num_ctx) == (0.4, 4096)
    task.params.max_tokens = 201
    with pytest.raises(ValueError):
        compile_routes(cfg, {})


@pytest.mark.parametrize(
    "bad",
    [
        "http://example.org",
        "https://user@host",
        "https://host/query?a=b",
        "https://host/#x",
        "https://host\\@example.org",
    ],
)
def test_invalid_origin(bad):
    cfg = local_config().model_dump()
    cfg["providers"][0]["endpoints"][0]["base_url"] = bad
    with pytest.raises(ValueError):
        compile_routes(RoutingConfig.model_validate(cfg), {})


def test_forbidden_options_are_not_clipped():
    params = Params(max_tokens=100, max_output_tokens=200, temperature=0.4, max_temperature=0.6)
    assert chat_payload(params, {"temperature": 0, "max_tokens": 200}, False) == {
        "temperature": 0,
        "max_tokens": 200,
    }
    assert chat_payload(params, {}, False) == {"temperature": 0.4, "max_tokens": 100}
    for request in [{"temperature": 1}, {"max_tokens": 201}, {"tools": [{}]}]:
        with pytest.raises(ParameterError):
            chat_payload(params, request, False)


def test_disabled_references_still_validate():
    cfg = local_config()
    cfg.models.pop(0)
    with pytest.raises(ValueError, match="decision"):
        compile_routes(cfg, {})


def test_key_origin_and_duplicate_quota():
    cfg = local_config()
    provider = cfg.providers[2]
    model = next(m for m in cfg.models if m.endpoint == "host65")
    host = origin(provider.endpoints[0].base_url)
    provider.keys = [Key(ref=k, project=k, name=k, origin=host) for k in ("a", "b")]
    model.key_refs = ["a", "b"]
    with pytest.raises(ValueError):
        compile_routes(cfg, {(provider.id, k): "same-secret" for k in model.key_refs})
    provider.endpoints[0].base_url = "http://192.168.1.25"
    with pytest.raises(ValueError):
        compile_routes(cfg, {(provider.id, k): k for k in model.key_refs})
