"""Internal inference listener. Only operator-defined routes may select an upstream."""

import asyncio
import os
from time import monotonic
from typing import Literal

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from movie_metadata.llm_budget import QuotaExhausted
from pydantic import BaseModel, Field, model_validator

import chat_transport
from dispatch import Route, Runtime
from routing import ParameterError, chat_payload
import zen_models

app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)


@app.exception_handler(RequestValidationError)
async def invalid_request(request, exc):
    return JSONResponse({"detail": "Invalid inference request"}, status_code=422)


def snapshot(request: Request):
    revision, routes = request.app.state.store.snapshot()
    return revision, routes.runtime if routes else None


@app.get("/health")
def health():
    return {"ok": True}


@app.get("/v1/config")
def config(request: Request):
    _, runtime = snapshot(request)
    if runtime is None:
        return dict(chat=[], decision=[], regex=[], decision_configured=False, chat_options={}, enabled=False)
    return runtime.config()


@app.get("/v1/tasks")
def tasks(request: Request):
    revision, runtime = snapshot(request)
    if runtime is None:
        return dict(revision=revision, independent_quotas=False, tasks=[], paid=None)
    return runtime.discovery(revision)


@app.get("/v1/models")
def models(request: Request):
    _, runtime = snapshot(request)
    if not runtime:
        return dict(models=[], error="Not configured")
    return dict(
        models=[
            dict(name=r.client.model, ollama=r.target is not None)
            for task in ("decision", "plot_local")
            for r in runtime.tasks.get(task, ())
        ],
        error=None,
    )


@app.get("/v1/budgets")
def budgets(request: Request):
    _, runtime = snapshot(request)
    if not runtime:
        return dict(budgets=[], errors=["Not configured"])
    return runtime.budgets(os.environ["LLM_BUDGET_DB"])


class ChatRequest(BaseModel, extra="forbid", allow_inf_nan=False):
    model: str | None = None
    purpose: str | None = None
    messages: list[dict] = Field(min_length=1)
    tools: list[dict] | None = None
    tool_choice: Literal["auto"] | None = None
    stream: bool = False
    temperature: float | None = Field(default=None, ge=0)
    max_tokens: int | None = Field(default=None, gt=0, strict=True)
    response_format: dict | None = None

    @model_validator(mode="after")
    def validate_request(self):
        if (self.model is None) == (self.purpose is None):
            raise ValueError("Specify either a route ID or a purpose")
        if self.response_format not in (None, {"type": "json_object"}, {"type": "text"}):
            raise ValueError("Unsupported response format")
        return self


class DecisionRequest(BaseModel, extra="forbid"):
    id: str | None = None
    purpose: str | None = None
    input_text: str
    questions: dict[str, dict] = Field(min_length=1, max_length=255)

    @model_validator(mode="after")
    def one_selector(self):
        if (self.id is None) == (self.purpose is None):
            raise ValueError("Specify either a route ID or a purpose")
        return self


def candidates(runtime: Runtime | None, key: str | None, purpose: str | None, *, typed: bool):
    if runtime is None:
        raise HTTPException(503, "Service not configured")
    if not typed and key in ("epg", "regex"):
        purpose = key
    if purpose is not None:
        if purpose not in runtime.tasks:
            raise HTTPException(404, "Unknown task")
        routes = runtime.tasks[purpose]
    else:
        if key not in runtime.by_id:
            raise HTTPException(404, "Unknown route")
        routes = (runtime.by_id[key],)
    compatible = [route for route in routes if route.typed == typed]
    if not compatible:
        raise HTTPException(422, "Incompatible request type")
    return compatible


async def probe(route: Route):
    started = monotonic()
    response = await chat_transport.complete(
        {
            "messages": [{"role": "user", "content": "Ready?"}],
            "max_tokens": 1,
        },
        route.client,
        target=route.target,
    )
    return monotonic() - started if response.status_code == 200 else None


async def readiness(client, route, seconds):
    settings = route.client
    base = settings.base_url.removesuffix("/v1")
    headers = {"Authorization": f"Bearer {settings.api_key}"} if settings.api_key else {}
    try:
        async with asyncio.timeout(seconds):
            response = await client.get(base + "/api/ps", headers=headers)
            response.raise_for_status()
            loaded = response.json()["models"]
            if not loaded:
                return "empty"
            if not any(item.get("name") == settings.model for item in loaded):
                return "busy"
            return await probe(route)
    except (TimeoutError, httpx.HTTPError, KeyError, ValueError, TypeError, AttributeError):
        return None


@app.get("/v1/chat/order")
async def order(request: Request):
    _, runtime = snapshot(request)
    if not runtime or runtime.options.preference != "fastest":
        return {"first": None}
    async with runtime.order_lock:
        if monotonic() >= runtime.next_probe:
            local = [r for r in runtime.tasks.get("chat", ()) if r.target]
            async with httpx.AsyncClient(trust_env=False) as client:
                results = await asyncio.gather(
                    *(readiness(client, r, runtime.options.ready_timeout_seconds) for r in local)
                )
            best = min(
                ((value, route.id) for route, value in zip(local, results) if isinstance(value, float)),
                default=None,
            )
            runtime.fastest = best[1] if best else None
            if best is None and "empty" in results:
                route = local[results.index("empty")]
                try:
                    async with asyncio.timeout(runtime.options.load_timeout_seconds):
                        if await probe(route) is not None:
                            runtime.fastest = route.id
                except TimeoutError:
                    pass
            runtime.next_probe = monotonic() + 30
    return {"first": runtime.fastest}


@app.post("/v1/chat/completions")
async def chat(request: Request, body: ChatRequest) -> Response:
    _, runtime = snapshot(request)
    steps = candidates(runtime, body.model, body.purpose, typed=False)
    if body.purpose == "chat" and runtime.automatic:
        steps = await asyncio.to_thread(runtime.interactive)
    payload = body.model_dump(exclude_none=True, exclude={"purpose"})
    payload["model"] = body.purpose or body.model
    exhausted = True
    for step in steps:
        try:
            outgoing = chat_payload(step.binding.params, payload, step.binding.allow_queries)
        except ParameterError as exc:
            raise HTTPException(422, dict(field=exc.field, limit=exc.limit)) from None
        response = await chat_transport.complete(outgoing, step.client, target=step.target)
        if response.status_code in (400, 413, 422):
            return response
        if response.status_code < 400:
            if step.binding.model.model == "auto":

                def remember():
                    zen_models.remember_success(step.client.base_url, step.client.model)

                if body.stream:
                    response.on_success = remember
                else:
                    remember()
            return response
        exhausted &= response.status_code == 429
    raise HTTPException(429 if exhausted else 503, "No available chat route")


@app.post("/v1/decisions")
def decisions(request: Request, body: DecisionRequest):
    _, runtime = snapshot(request)
    exhausted = True
    for step in candidates(runtime, body.id, body.purpose, typed=True):
        try:
            answers, tokens = step.client._decisions_request(
                body.input_text, body.questions, wait=False, attempts=1
            )
        except QuotaExhausted:
            continue
        except (RuntimeError, ValueError, OSError):
            exhausted = False
            continue
        return dict(answers=answers, model=step.client.model, usage={"total_tokens": tokens})
    raise HTTPException(429 if exhausted else 503, "No available decision route")
