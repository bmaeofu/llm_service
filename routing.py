"""Validate the complete editor document before publishing any provider bindings."""

from __future__ import annotations

from dataclasses import dataclass, field
from ipaddress import ip_address, ip_network
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, PositiveFloat, PositiveInt, field_validator
from movie_metadata.llm_provider import DECISION_PROTOCOLS

Slug = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_-]{0,62}$")]
Name = Annotated[str, Field(min_length=1, max_length=128)]
Temperature = Annotated[float, Field(ge=0, le=2)]
BUILTINS = {"decision": "decision", "chat": "chat", "regex": "chat", "plot_local": "chat", "epg": "chat"}
LOCAL = {"regex", "epg", "plot_local"}
# Only chat steps generate plot text. Typed Decisions return a probability.
PLOT_OUTPUT_LIMITS = dict.fromkeys(("decision", "plot_local"), 100)
LAN = tuple(map(ip_network, ("192.168.0.0/16", "172.16.0.0/12", "10.0.0.0/8", "127.0.0.0/8")))


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, str_strip_whitespace=True)


class Named(Strict):
    id: Slug
    name: Name
    enabled: bool = True


class Key(Strict):
    ref: Slug
    name: Name
    project: Slug
    origin: str
    enabled: bool = True
    has_secret: bool = False

    @field_validator("origin")
    @classmethod
    def normalize(cls, value):
        return origin(value)


def origin(url: str) -> str:
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError:
        raise ValueError("Ungültige Adresse") from None
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.hostname
        or parsed.username is not None
        or port == 0
        or any(c in url for c in "?#\\")
        or any(ord(c) < 33 for c in url)
    ):
        raise ValueError("Adresse ohne Zugangsdaten, Query oder Fragment angeben")
    host = parsed.hostname
    if ":" in host:
        host = f"[{host}]"
    suffix = f":{port}" if port and port != (443 if parsed.scheme == "https" else 80) else ""
    return f"{parsed.scheme}://{host}{suffix}"


class Endpoint(Strict):
    id: Slug
    api: Literal["decisions", "systemone", "openai", "ollama"]
    base_url: str
    auth: Literal["", "bearer", "x-goog-api-key", "x-api-key"] = ""
    max_parallel: PositiveInt = 1

    @field_validator("base_url")
    @classmethod
    def url(cls, value, info):
        base = origin(value)
        if base.startswith("http:"):
            if info.data.get("api") != "ollama":
                raise ValueError("HTTPS erforderlich")
            try:
                address = ip_address(urlsplit(base).hostname)
            except ValueError:
                raise ValueError("HTTP nur mit lokaler IP-Adresse") from None
            if not any(address in net for net in LAN):
                raise ValueError("HTTP nur im LAN")
        return base + urlsplit(value).path.rstrip("/")


class Provider(Named):
    keys: list[Key] = Field(default_factory=list)
    endpoints: list[Endpoint] = Field(default_factory=list)


class Params(Strict):
    temperature: Temperature | None = None
    max_temperature: Temperature | None = None
    max_tokens: PositiveInt | None = None
    max_output_tokens: PositiveInt | None = None
    reasoning: str | None = None
    timeout: PositiveFloat | None = None
    num_ctx: PositiveInt | None = None
    keep_alive: str | None = None


class ParameterError(ValueError):
    def __init__(self, field: str, limit):
        super().__init__(field)
        self.field, self.limit = field, limit


def chat_payload(params: Params, payload: dict, allow_queries: bool) -> dict:
    if payload.get("tools") and not allow_queries:
        raise ParameterError("tools", False)
    temperature = payload.get("temperature", params.temperature)
    if temperature is None:
        temperature = 0.2 if payload.get("tools") else 0
    if temperature > params.max_temperature:
        raise ParameterError("temperature", params.max_temperature)
    maximum = payload.get("max_tokens", params.max_tokens)
    cap = params.max_output_tokens or params.num_ctx
    if maximum is not None and cap and maximum > cap:
        raise ParameterError("max_tokens", cap)
    result = dict(payload, temperature=temperature)
    if maximum is not None:
        result["max_tokens"] = maximum
    return result


class Model(Named, Params):
    endpoint: Slug
    model: Annotated[str, Field(pattern=r"^[\w.+@-]+(?:[/:][\w.+@-]+)*$")]
    key_refs: list[Slug] = Field(default_factory=list)
    rpm: PositiveInt | None = None
    tpm: PositiveInt | None = None
    rpd: PositiveInt | None = None
    slow_timeout: PositiveFloat | None = None


class Step(Strict):
    model_id: Slug
    allow_queries: bool | None = None
    params: Params = Field(default_factory=Params)


class Task(Named):
    kind: Literal["decision", "chat"]
    steps: list[Step] = Field(default_factory=list)
    params: Params = Field(default_factory=Params)


class Options(Strict):
    allow_queries: bool = True
    result_chars: int = Field(default=4000, ge=500, le=20000)
    history_messages: int = Field(default=12, ge=2, le=200)
    preference: Literal["configured", "fastest"] = "configured"
    ready_timeout_seconds: float = Field(default=3, gt=0, le=120)
    load_timeout_seconds: float = Field(default=30, gt=0, le=300)
    queue_timeout_seconds: float = Field(default=3, ge=0)
    paid_model_id: Slug | None = None
    independent_quotas: bool = False


class RoutingConfig(Strict):
    providers: list[Provider]
    models: list[Model]
    tasks: list[Task]
    options: Options = Field(default_factory=Options)


def effective(api: str, model: Model, task: Params, step: Params) -> Params:
    fields = set(Params.model_fields)
    if api in DECISION_PROTOCOLS:
        fields = {"timeout"}
    elif api != "ollama":
        fields -= {"num_ctx", "keep_alive"}
    explicit = step.model_dump(exclude_none=True)
    if explicit.keys() - fields:
        raise ValueError(f"{model.id}: Parameter nicht mit {api} kompatibel")
    values = model.model_dump(include=fields, exclude_none=True)
    values.update(task.model_dump(include=fields, exclude_none=True))
    values.update(explicit)
    values.setdefault("timeout", 60 if api == "ollama" else 30)
    if api == "ollama":
        values.setdefault("reasoning", "none")
        values.setdefault("keep_alive", "15m")
    if api not in DECISION_PROTOCOLS:
        values.setdefault("max_temperature", 2)
        values.setdefault("max_tokens", values.get("max_output_tokens"))
    params = Params(**values)
    if (
        (params.temperature or 0) > (params.max_temperature or 0)
        or (params.max_output_tokens and (params.max_tokens or 0) > params.max_output_tokens)
        or (params.num_ctx and (params.max_output_tokens or params.max_tokens or 0) > params.num_ctx)
    ):
        raise ValueError(f"{model.id}: Standardwert oder Obergrenze zu hoch")
    return params


@dataclass(frozen=True)
class Binding:
    model: Model
    endpoint: Endpoint
    params: Params
    credentials: tuple[str, ...] = field(repr=False)
    projects: tuple[str, ...]
    allow_queries: bool


@dataclass(frozen=True)
class Routes:
    tasks: dict[str, tuple[Binding, ...]]
    options: Options
    paid: Binding | None
    catalog: dict[str, Task] = field(repr=False)
    runtime: object = field(init=False, repr=False, compare=False)

    def __post_init__(self):
        from dispatch import Runtime

        object.__setattr__(self, "runtime", Runtime(self))


def _index(items, attr="id"):
    result = {getattr(item, attr): item for item in items}
    if len(result) != len(items):
        raise ValueError("Doppelte Kennung")
    return result


def compile_routes(config: RoutingConfig, secrets: dict[tuple[str, str], str]) -> Routes:
    providers = _index(config.providers)
    models = _index(config.models)
    tasks = _index(config.tasks)
    for key, kind in BUILTINS.items():
        if key not in tasks or tasks[key].kind != kind:
            raise ValueError(f"{key}: Standardaufgabe fehlt oder Typ geändert")
    endpoints = {}
    material = set()
    for provider in providers.values():
        keys = _index(provider.keys, "ref")
        for key in provider.keys:
            secret = secrets.get((provider.id, key.ref), "")
            if (
                not secret.strip()
                or secret in material
                or not secret.isascii()
                or any(ord(c) < 33 or ord(c) > 126 for c in secret)
            ):
                raise ValueError(f"{provider.id}/{key.ref}: Schlüssel fehlt, ist doppelt oder ungültig")
            material.add(secret)
            if not any(origin(ep.base_url) == key.origin for ep in provider.endpoints):
                raise ValueError(f"{key.ref}: Kein passender Endpunkt")
        for ep in provider.endpoints:
            if ep.id in endpoints or (ep.auth not in ("", "bearer") and ep.api not in DECISION_PROTOCOLS):
                raise ValueError(f"{ep.id}: Endpunkt doppelt oder Anmeldung ungültig")
            endpoints[ep.id] = (provider, ep, keys)
    resolved, quotas = {}, {}
    for model in models.values():
        if model.endpoint not in endpoints:
            raise ValueError(f"{model.id}: Verwendeter Endpunkt fehlt")
        provider, ep, keys = endpoints[model.endpoint]
        if len(set(model.key_refs)) != len(model.key_refs) or any(
            ref not in keys or keys[ref].origin != origin(ep.base_url) for ref in model.key_refs
        ):
            raise ValueError(f"{model.id}: Schlüssel fehlt, ist doppelt oder gehört zu einem anderen Host")
        refs = [ref for ref in model.key_refs if keys[ref].enabled]
        if provider.enabled and model.enabled and not refs and (ep.api != "ollama" or model.key_refs):
            raise ValueError(f"{model.id}: Aktiver API-Schlüssel erforderlich")
        creds = tuple(secrets[provider.id, ref] for ref in refs) or ("",)
        projects = tuple(f"{provider.id}:{keys[ref].project}" for ref in refs) or ("anonymous",)
        if ep.api in DECISION_PROTOCOLS:
            for name, default in [("rpm", 190), ("tpm", 48000), ("rpd", 10000)]:
                if name not in model.model_fields_set:
                    setattr(model, name, default)
        if provider.enabled and model.enabled:
            base = (
                ep.base_url.removesuffix(DECISION_PROTOCOLS[ep.api].path)
                if ep.api in DECISION_PROTOCOLS
                else ep.base_url
            )
            for project in projects:
                limits = (model.rpm, model.tpm, model.rpd)
                if quotas.setdefault((base, model.model, project), limits) != limits:
                    raise ValueError(f"{model.id}: Widersprüchliche Projektlimits")
        resolved[model.id] = (provider.enabled and model.enabled, ep, creds, projects)

    compiled = {}
    for task in tasks.values():
        _index(task.steps, "model_id")
        active = []
        for index, step in enumerate(task.steps):
            if step.model_id not in models:
                raise ValueError(f"{task.id}: Verwendetes Modell {step.model_id} fehlt")
            model = models[step.model_id]
            enabled, ep, creds, projects = resolved[model.id]
            if (
                (task.id in LOCAL and ep.api != "ollama")
                or (task.kind == "chat" and ep.api in DECISION_PROTOCOLS)
                or (task.kind == "decision" and task.id != "decision" and ep.api not in DECISION_PROTOCOLS)
                or (step.allow_queries and task.id != "chat")
                or (model.model == "auto" and not (task.id == "chat" and ep.api == "openai" and index > 0))
            ):
                raise ValueError(f"{task.id}: Modell {model.id} nicht zulässig")
            params = effective(ep.api, model, task.params, step.params)
            if task.id in PLOT_OUTPUT_LIMITS and ep.api not in DECISION_PROTOCOLS:
                # Apply after inheritance, including for previously saved revisions.
                limit = PLOT_OUTPUT_LIMITS[task.id]
                limit = min(limit, params.max_output_tokens or params.num_ctx or limit)
                params.max_output_tokens = limit
                params.max_tokens = min(params.max_tokens or limit, limit)
            if task.enabled and enabled:
                allow = step.allow_queries if step.allow_queries is not None else index == 0
                active.append(
                    Binding(
                        model,
                        ep,
                        params,
                        creds,
                        projects,
                        task.id == "chat" and config.options.allow_queries and allow,
                    )
                )
        if task.enabled:
            if not active or active[0].model.model == "auto":
                raise ValueError(f"{task.id}: Kein aktives Hauptmodell")
            compiled[task.id] = tuple(active)
    paid = None
    key = config.options.paid_model_id
    if key:
        if key not in models or not resolved[key][0] or "chat" not in compiled:
            raise ValueError("Bezahltes Modell oder Chat nicht aktiv")
        _, ep, creds, projects = resolved[key]
        model = models[key]
        if (
            ep.api != "openai"
            or model.model in ("auto", compiled["chat"][0].model.model)
            or any(step.model_id == key for task in tasks.values() for step in task.steps)
        ):
            raise ValueError("Separates kostenpflichtiges Chatmodell auswählen")
        paid = Binding(model, ep, effective(ep.api, model, Params(), Params()), creds, projects, False)
    return Routes(compiled, config.options, paid, tasks)


def starter_config() -> RoutingConfig:
    google = "https://generativelanguage.googleapis.com/v1beta"
    providers = [
        Provider(
            id="google",
            name="Google",
            endpoints=[
                Endpoint(id="gemini", api="decisions", base_url=google),
                Endpoint(id="flash", api="openai", base_url=google + "/openai"),
            ],
        ),
        Provider(
            id="nvidia",
            name="NVIDIA",
            endpoints=[
                Endpoint(
                    id="nemotron", api="systemone", base_url="https://integrate.api.nvidia.com/v1/systemone"
                )
            ],
        ),
    ]
    models = [
        Model(
            id="primary",
            name="Gemini Decision",
            endpoint="gemini",
            model="gemini-decision-2",
            rpm=190,
            tpm=48000,
            rpd=10000,
            timeout=30,
        ),
        Model(
            id="secondary",
            name="Nemotron Decision",
            endpoint="nemotron",
            model="nvidia/nemotron-3.5-decision-8b",
            rpm=35,
            tpm=48000,
            rpd=10000,
            timeout=30,
        ),
        Model(
            id="flash-lite",
            name="Flash Lite",
            endpoint="flash",
            model="gemini-3.5-flash-lite",
            rpm=10,
            timeout=30,
            slow_timeout=90,
        ),
    ]
    for host, port in [("65", 11434), ("75", 11435)]:
        ep = Endpoint(id="host" + host, api="ollama", base_url=f"http://192.168.178.{host}:{port}/v1")
        providers.append(Provider(id="ollama" + host, name="Ollama ." + host, endpoints=[ep]))
        for name, model in [("qwen", "qwen2.5-coder:3b"), ("spark", "spark-x2.5-4b-ctx8k-temp0")]:
            models.append(
                Model(
                    id=name + host,
                    name=f"{name.title()} .{host}",
                    endpoint=ep.id,
                    model=model,
                    reasoning="none",
                    keep_alive="15m",
                    timeout=60,
                    slow_timeout=60,
                )
            )
    tasks = [
        Task(
            id=key, name=name, kind=BUILTINS[key], enabled=key != "epg", steps=[Step(model_id=m) for m in ids]
        )
        for key, name, ids in [
            ("decision", "Decision", ["primary", "secondary"]),
            ("chat", "Chat", ["flash-lite"]),
            ("regex", "Regex", ["qwen65", "qwen75"]),
            ("plot_local", "Plot lokal", ["spark75", "spark65"]),
            ("epg", "EPG", ["spark75", "qwen65"]),
        ]
    ]
    return RoutingConfig(providers=providers, models=models, tasks=tasks)
