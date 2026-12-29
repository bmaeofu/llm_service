"""Internal LLM gateway. Only server configuration can name upstream hosts."""

import asyncio
import hashlib
import logging
import os
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from threading import Lock
from time import monotonic
from typing import Literal
from urllib.parse import urlsplit

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import Response
from movie_metadata import llm_service
from movie_metadata.llm_chat import Settings
from movie_metadata.llm_provider import DECISION_PROTOCOLS, load_configured_endpoints
from pydantic import BaseModel, Field

import chat_transport
import zen_models


def enabled(name, default=False):
    value = os.getenv(name, '').strip().lower()
    return value in ('true', '1', 'yes', 'on') if value else default


def route_id(role, endpoint):
    identity = f'{endpoint.api}:{endpoint.base_url.rstrip("/")}:{endpoint.model}'
    return role + '-' + hashlib.sha256(identity.encode()).hexdigest()[:24]


def chat_settings(prefix, primary=None):
    settings = Settings.from_env(prefix=prefix)
    think = os.getenv(prefix + 'THINK', '').strip()
    if not settings.reasoning:
        if think:
            settings.reasoning = 'enabled' if enabled(prefix + 'THINK') else 'none'
        elif primary:
            settings.reasoning = primary.reasoning
    if not os.getenv(prefix + 'TIMEOUT_SECONDS'):
        settings.timeout = primary.timeout if primary else 30
    if not os.getenv(prefix + 'SLOW_TIMEOUT_SECONDS'):
        settings.slow_timeout = primary.slow_timeout if primary else 90
    return settings


def decision_defaults():
    """Normalize once, before the library initializes any of its provider clients."""
    for prefix in ('LLM_DECISION_', 'LLM_DECISION_FALLBACK_'):
        parent = 'LLM_CHAT_' if prefix == 'LLM_DECISION_' else 'LLM_DECISION_'
        model = os.getenv(prefix + 'MODEL', '').strip()
        url = os.getenv(prefix + 'BASE_URL', '').strip()
        if not model and not url:
            continue
        model = model or os.getenv(parent + 'MODEL', '')
        os.environ[prefix + 'MODEL'] = model
        if not os.getenv(prefix + 'API'):
            os.environ[prefix + 'API'] = 'decisions' if model.startswith('gemini-decision-') else 'openai'
        if not url and os.environ[prefix + 'API'] == 'decisions':
            url = 'https://generativelanguage.googleapis.com/v1beta'
        parent_url = os.getenv(parent + 'BASE_URL', '')
        url = url or parent_url
        os.environ[prefix + 'BASE_URL'] = url
        # A fallback at a different origin must have its own credentials.
        if url and parent_url and not os.getenv(prefix + 'API_KEY'):
            if urlsplit(url)[:2] == urlsplit(parent_url)[:2]:
                os.environ[prefix + 'API_KEY'] = os.getenv(parent + 'API_KEY', '')
        if os.getenv(prefix + 'API') not in DECISION_PROTOCOLS:
            continue
        for key, default in [('RPM', '190'), ('TPM', '48000'), ('RPD', '10000')]:
            if not os.getenv(prefix + key):
                os.environ[prefix + key] = os.getenv('LLM_DECISION_' + key) or default


class Routes:
    def __init__(self):
        self.chat = {}
        self.decisions = {}
        self.catalog_lock = Lock()
        self.order_lock = asyncio.Lock()
        self.fastest = None
        self.next_probe = 0.0
        self.primary = chat_settings('LLM_CHAT_')
        self.fallback = chat_settings('LLM_CHAT_FALLBACK_', self.primary)
        self.legacy = []
        for suffix in ('', '_FALLBACK'):
            url = os.getenv('OLLAMA_BASE_URL' + suffix, '').strip()
            model = (os.getenv('OLLAMA_MODEL' + suffix) or os.getenv('OLLAMA_MODEL', '')).strip()
            if url and model:
                self.legacy.append(Settings(base_url=url, model=model, rpm=0,
                                            api_key='' if suffix else os.getenv('LLM_API_KEY', '')))
        providers = load_configured_endpoints(
            os.environ, on_error=lambda role, reason: logging.getLogger(__name__).warning('Skipping %s: %s', role, reason)
        )
        self.decision_configured = providers is not None
        self.decision = []
        for endpoint in providers or ():
            fallback = endpoint.role == 'fallback'
            if endpoint.api in DECISION_PROTOCOLS:
                key = route_id('decision-' + endpoint.role, endpoint)
                self.decisions[key] = endpoint
                self.decision.append(dict(id=key, model=endpoint.model, api=endpoint.api,
                                          typed=True, fallback=fallback, timeout_seconds=4 * endpoint.timeout + 180))
            else:
                prefix = 'LLM_DECISION_FALLBACK_' if fallback else 'LLM_DECISION_'
                settings = chat_settings(prefix)
                settings.budget = endpoint.budget
                self.decision.append(self.register('decision', settings, fallback))
        self.regex = [self.register('legacy', item, i > 0) for i, item in enumerate(self.legacy)]
        self.primary_route = self.register('chat', self.primary) if self.primary.enabled() else None

    def register(self, role, settings, fallback=False):
        if settings.api not in ('openai', 'ollama'):
            raise ValueError(f'Unsupported chat protocol for {role}')
        key = route_id(role + ('-fallback' if fallback else ''), settings)
        self.chat[key] = settings
        return dict(id=key, api=settings.api, model=settings.model, fallback=fallback,
                    allow_queries=enabled('LLM_CHAT_FALLBACK_ALLOW_QUERIES' if fallback else 'LLM_CHAT_ALLOW_QUERIES', not fallback),
                    num_ctx=settings.num_ctx, timeout_seconds=settings.timeout + settings.slow_timeout + 90)

    def config(self):
        chat = [self.primary_route] if self.primary_route else list(self.regex)
        if self.fallback.enabled():
            fb = self.fallback
            free = zen_models.fetch_free_models(fb.base_url, fb.api_key, timeout=1) if fb.api == 'openai' else []
            with self.catalog_lock:
                for name in zen_models.fallback_candidates(fb.base_url, fb.model, free):
                    chat.append(self.register('chat', replace(fb, model=name), True))
        options = dict(allow_queries=enabled('LLM_CHAT_ALLOW_QUERIES', True),
                       result_chars=self.primary.result_chars,
                       history_messages=int(os.getenv('LLM_CHAT_HISTORY_MESSAGES') or 12),
                       preference=os.getenv('LLM_CHAT_ORDER') or 'configured',
                       ready_timeout_seconds=float(os.getenv('LLM_CHAT_READY_TIMEOUT_SECONDS') or 5),
                       load_timeout_seconds=float(os.getenv('LLM_CHAT_LOAD_TIMEOUT_SECONDS') or 15))
        return dict(chat=chat, decision=self.decision, decision_configured=self.decision_configured,
                    regex=self.regex, chat_options=options,
                    enabled=enabled('LLM_ENABLED') and bool(self.regex),
                    minimum_confidence=float(os.getenv('LLM_MINIMUM_CONFIDENCE') or 0),
                    genre_prompt=os.getenv('LLM_GENRE_PROMPT', ''))


@asynccontextmanager
async def lifespan(app):
    Path(os.environ['LLM_BUDGET_DB']).parent.mkdir(exist_ok=True, parents=True)
    decision_defaults()
    app.state.routes = Routes()
    yield


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


@app.get('/health')
def health():
    return {'ok': True}


@app.get('/v1/config')
def config(request: Request):
    return request.app.state.routes.config()


class ChatRequest(BaseModel, extra='forbid'):
    model: str
    messages: list[dict] = Field(min_length=1)
    tools: list[dict] | None = None
    tool_choice: Literal['auto'] | None = None
    stream: bool = False
    temperature: float | None = None
    max_tokens: int | None = Field(default=None, gt=0)
    response_format: dict | None = None


async def readiness(client, settings, seconds):
    """Probe only local native hosts. Do not evict an unrelated loaded model."""
    base = settings.base_url.rstrip('/').removesuffix('/v1')
    try:
        async with asyncio.timeout(seconds):
            response = await client.get(base + '/api/ps')
            response.raise_for_status()
            models = response.json()['models']
            if not models:
                return 'empty'
            if not any(item.get('name') == settings.model for item in models):
                return 'busy'
            return await probe(settings)
    except (TimeoutError, httpx.HTTPError, KeyError, ValueError, TypeError, AttributeError):
        return None


async def probe(settings):
    started = monotonic()
    response = await chat_transport.complete({
        'model': 'probe', 'messages': [{'role': 'user', 'content': 'Ready?'}], 'max_tokens': 1
    }, settings)
    return monotonic() - started if response.status_code == 200 else None


@app.get('/v1/chat/order')
async def order(request: Request):
    routes = request.app.state.routes
    async with routes.order_lock:
        if monotonic() >= routes.next_probe:
            candidates = [(key, item) for key, item in routes.chat.items()
                          if item.api == 'ollama' and key.startswith('chat-')]
            ready = float(os.getenv('LLM_CHAT_READY_TIMEOUT_SECONDS') or 5)
            async with httpx.AsyncClient(trust_env=False) as client:
                results = await asyncio.gather(*(readiness(client, item, ready) for _, item in candidates))
            best = min(((value, key) for (key, _), value in zip(candidates, results)
                        if isinstance(value, float)), default=None)
            routes.fastest = best[1] if best else None
            if best is None and 'empty' in results:
                key, item = candidates[results.index('empty')]
                try:
                    async with asyncio.timeout(float(os.getenv('LLM_CHAT_LOAD_TIMEOUT_SECONDS') or 15)):
                        if await probe(item) is not None:
                            routes.fastest = key
                except TimeoutError:
                    pass
            routes.next_probe = monotonic() + 30
    return {'first': routes.fastest}


@app.post('/v1/chat/completions')
async def chat(request: Request, body: ChatRequest) -> Response:
    routes = request.app.state.routes
    if body.model == 'epg':
        settings = routes.legacy[0] if routes.legacy and enabled('LLM_ENABLED') else None
    else:
        settings = routes.chat.get(body.model)
    if not settings:
        raise HTTPException(404, 'Unknown chat route')
    payload = body.model_dump(exclude_none=True)
    if body.model.startswith('legacy-'):
        payload['keep_alive'] = '15m'
    response = await chat_transport.complete(payload, settings)
    if body.model == 'epg' and response.status_code >= 400 and len(routes.legacy) > 1:
        return await chat_transport.complete(payload, routes.legacy[1])
    if response.status_code == 200 and body.model.startswith('chat-fallback-'):
        def remember():
            zen_models.remember_success(settings.base_url, settings.model)
        if body.stream:
            response.on_success = remember
        else:
            remember()
    return response


class DecisionRequest(BaseModel, extra='forbid'):
    id: str
    input_text: str
    questions: dict[str, dict] = Field(min_length=1, max_length=255)


@app.post('/v1/decisions')
def decisions(request: Request, body: DecisionRequest):
    endpoint = request.app.state.routes.decisions.get(body.id)
    if endpoint is None:
        raise HTTPException(404, 'Unknown decision route')
    try:
        return {'answers': endpoint.decisions_batch(body.input_text, body.questions, wait=True, attempts=4)}
    except (RuntimeError, ValueError, OSError):
        raise HTTPException(503, 'Decision provider unavailable') from None


def shared(operation, payload):
    try:
        return llm_service.handle(operation, payload)
    except ValueError:
        raise HTTPException(422, 'Invalid model request') from None
    except (RuntimeError, OSError):
        raise HTTPException(503, 'Model unavailable') from None


@app.get('/v1/{operation}')
def metadata(operation: Literal['models', 'budgets']):
    return shared(operation, {})


@app.post('/v1/{operation}')
def execute(operation: Literal['plot', 'classify', 'preflight'], payload: dict):
    return shared(operation, payload)
