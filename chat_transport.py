"""Budgeted upstream chat requests with OpenAI JSON and SSE responses."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from functools import partial
from time import time
from uuid import uuid4

import anyio
import httpx
from fastapi import Response
from fastapi.responses import JSONResponse, StreamingResponse
from movie_metadata.llm_chat import Settings
from movie_metadata.ollama_profiles import ReadinessError, Target
from movie_metadata.ollama_slots import OllamaBusy, async_slot


_log = logging.getLogger(__name__)


class _Failure(Exception):
    def __init__(self, status: int, *, stream_rejected: bool = False, retry_after: str | None = None):
        self.retry_after = retry_after
        self.status = status
        message = {429: 'Chat rate limit reached', 504: 'Chat timed out'}.get(status, 'Chat request failed')
        if stream_rejected:
            message = 'Chat streaming rejected'
        self.body = {'error': {'message': message, 'code': status}}


def _native_history(messages: list[dict]) -> list[dict]:
    names = {}
    result = []
    for message in messages:
        item = {'role': message['role'], 'content': message.get('content') or ''}
        if message.get('tool_calls'):
            calls = []
            for call in message['tool_calls']:
                function = call['function']
                names[call['id']] = function['name']
                arguments = json.loads(function.get('arguments') or '{}')
                if not isinstance(arguments, dict):
                    raise ValueError('Invalid tool arguments')
                calls.append({'function': {'name': function['name'], 'arguments': arguments}})
            item['tool_calls'] = calls
        elif message['role'] == 'tool':
            item['tool_name'] = names[message['tool_call_id']]
        result.append(item)
    return result


def _request(body: dict, settings: Settings) -> tuple[str, dict]:
    base = settings.base_url.rstrip('/')
    tools = body.get('tools')
    temperature = body.get('temperature', 0.2 if tools else 0)
    payload = {'model': settings.model, 'messages': body['messages']}
    format_spec = body.get('response_format')
    json_mode = format_spec == {'type': 'json_object'}
    if not json_mode and format_spec not in (None, {'type': 'text'}):
        raise _Failure(422)
    if tools:
        payload['tools'] = tools
    if settings.api == 'ollama':
        payload['messages'] = _native_history(body['messages'])
        payload['stream'] = bool(body.get('stream'))
        if json_mode:
            payload['format'] = 'json'
        options = payload['options'] = {'temperature': temperature}
        if settings.num_ctx:
            options['num_ctx'] = settings.num_ctx
        if body.get('max_tokens') is not None:
            options['num_predict'] = body['max_tokens']
        if settings.reasoning:
            payload['think'] = settings.reasoning != 'none'
        return base.removesuffix('/v1') + '/api/chat', payload
    if settings.api != 'openai':
        raise _Failure(503)
    if base.count('/') <= 2:
        base += '/v1'
    payload['temperature'] = temperature
    if json_mode:
        payload['response_format'] = {'type': 'json_object'}
    if body.get('max_tokens') is not None:
        payload['max_tokens'] = body['max_tokens']
    if tools:
        payload['tool_choice'] = 'auto'
    if body.get('stream'):
        payload.update(stream=True, stream_options={'include_usage': True})
    if settings.reasoning and settings.reasoning != 'enabled':
        payload['reasoning_effort'] = settings.reasoning
    return base + '/chat/completions', payload


def _usage(data: dict, native: bool) -> dict:
    usage = data if native else data.get('usage') or {}
    incoming = usage.get('prompt_eval_count' if native else 'prompt_tokens')
    outgoing = usage.get('eval_count' if native else 'completion_tokens')
    total = usage.get('total_tokens')
    complete = all(type(n) is int and n >= 0 for n in (incoming, outgoing))
    if type(total) is not int or total <= 0:
        if not complete or not incoming + outgoing:
            return {}
        total = incoming + outgoing
    if not complete:
        return {'total_tokens': total}
    return {'prompt_tokens': incoming, 'completion_tokens': outgoing, 'total_tokens': total}


def _message(part: dict, native: bool, stream: bool, offset: int) -> dict:
    result = {key: part[key] for key in ('role', 'content', 'refusal') if key in part}
    if not stream:
        result.setdefault('role', 'assistant')
    if result.get('content') is not None and not isinstance(result['content'], str):
        raise ValueError('Invalid content')
    calls = []
    for index, call in enumerate(part.get('tool_calls') or [], offset):
        if native:
            function = call['function']
            arguments = function.get('arguments') or {}
            call = {'id': 'call_' + uuid4().hex, 'type': 'function', 'function': {
                'name': function['name'],
                'arguments': arguments if isinstance(arguments, str) else json.dumps(arguments, ensure_ascii=False),
            }}
        if stream and 'index' not in call:
            call = {**call, 'index': index}
        calls.append(call)
    if calls:
        result['tool_calls'] = calls
    return result


async def _stream(response: httpx.Response, native: bool, model: str) -> AsyncIterator[dict]:
    """Normalize NDJSON and SSE, including hosts returning a single JSON message."""
    if response.headers.get('content-type', '').startswith('application/json'):
        await response.aread()
        result = _json_reply(response, native)
        choice = result['choices'][0]
        choice['delta'] = _message(choice.pop('message'), False, True, 0)
        model = result.get('model', model)
        yield {'model': model, 'choices': [choice]}
        if 'usage' in result:
            yield {'model': model, 'choices': [], 'usage': result['usage']}
        return
    usage = {}
    finished = False
    has_output = False
    offset = 0
    async for line in response.aiter_lines():
        if not line or line.startswith((':', 'event:', 'id:', 'retry:')):
            continue
        raw = line.removeprefix('data:').strip()
        if not raw:
            continue
        if raw == '[DONE]':
            finished = True
            break
        data = json.loads(raw)
        if data.get('error'):
            raise _Failure(502)
        usage = _usage(data, native) or usage
        if isinstance(data.get('model'), str) and data['model']:
            model = data['model']
        if native:
            part = _message(data.get('message') or {}, True, True, offset)
            offset += len(part.get('tool_calls', ()))
            if part.get('content') or part.get('tool_calls'):
                has_output = True
                yield {'model': model, 'choices': [{'index': 0, 'delta': part, 'finish_reason': None}]}
            if data.get('done', 'message' in data):
                finished = True
                reason = data.get('done_reason') or 'stop'
                if offset and reason == 'stop':
                    reason = 'tool_calls'
                yield {'model': model, 'choices': [{'index': 0, 'delta': {}, 'finish_reason': reason}]}
                break
        elif data.get('choices'):
            choice = data['choices'][0]
            part = _message(choice.get('delta') or choice.get('message') or {}, False, True, 0)
            if part.get('content') or part.get('tool_calls') or part.get('refusal'):
                has_output = True
            reason = choice.get('finish_reason')
            if 'message' in choice and not reason:
                reason = 'tool_calls' if part.get('tool_calls') else 'stop'
            finished = finished or bool(reason)
            yield {'model': model, 'choices': [{'index': 0, 'delta': part, 'finish_reason': reason}]}
    if not finished or not has_output:
        raise _Failure(502)
    if usage:
        yield {'model': model, 'choices': [], 'usage': usage}


def _json_reply(response: httpx.Response, native: bool) -> dict:
    data = response.json()
    if data.get('error'):
        raise _Failure(502)
    choice = data if native else data['choices'][0]
    message = _message(choice['message'], native, False, 0)
    if not (message.get('content') or message.get('tool_calls') or message.get('refusal')):
        raise _Failure(502)
    reason = choice.get('done_reason' if native else 'finish_reason') or 'stop'
    if message.get('tool_calls') and reason == 'stop':
        reason = 'tool_calls'
    result = {'choices': [{'index': 0, 'message': message, 'finish_reason': reason}]}
    if isinstance(data.get('model'), str) and data['model']:
        result['model'] = data['model']
    if usage := _usage(data, native):
        result['usage'] = usage
    return result


async def _run_sync(call, *, on_cancel=None):
    # Cancelling to_thread doesn't stop its worker. Drain it before giving the
    # host to another request, including on repeated disconnect cancellation.
    worker = asyncio.create_task(asyncio.to_thread(call))
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError as cancelled:
        with anyio.CancelScope(shield=True):
            while not worker.done():
                try:
                    await asyncio.shield(worker)
                except asyncio.CancelledError:
                    continue
                except RuntimeError:
                    break
            if not worker.cancelled() and worker.exception() is None and on_cancel:
                await _run_sync(partial(on_cancel, worker.result()))
        raise cancelled


async def _prepare(target: Target) -> None:
    try:
        await _run_sync(target.prepare)
    except ReadinessError as exc:
        if exc.status == 429:
            raise _Failure(429, retry_after=exc.retry_after) from None
        raise _Failure(503) from None
    except RuntimeError:
        _log.warning('Ollama model unavailable')
        raise _Failure(503) from None


@asynccontextmanager
async def _chat_slot(settings: Settings, target: Target | None) -> AsyncIterator[None]:
    if settings.api != 'ollama':
        yield
        return
    options = {} if target is None else {'max_parallel': target.max_parallel, 'queue_timeout': target.queue_timeout}
    try:
        async with async_slot(settings.base_url, settings.model, **options):
            yield
    except OllamaBusy:
        _log.warning('Ollama server busy')
        raise _Failure(503) from None


async def _responses(body: dict, settings: Settings, *, target: Target | None = None) -> AsyncGenerator[dict, None]:
    try:
        url, payload = _request(body, settings)
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise _Failure(400) from exc
    native = settings.api == 'ollama'
    if native and target is not None and target.keep_alive:
        payload['keep_alive'] = target.keep_alive
    stream = bool(payload.get('stream'))
    timeout = settings.timeout
    retry_tool = native and bool(payload.get('tools'))
    budget = settings.budget
    excluded = frozenset()
    failure = 429
    async with _chat_slot(settings, target), httpx.AsyncClient(follow_redirects=False) as client:
        while True:
            content = json.dumps(payload, ensure_ascii=False, separators=(',', ':'))
            estimate = max(1, (len(content) + settings.result_chars) // 3)
            try:
                index, event = await _run_sync(
                    partial(budget.acquire, estimate, wait=False, exclude=excluded),
                    on_cancel=lambda reservation: budget.release(reservation[1]),
                )
            except RuntimeError:
                raise _Failure(failure) from None
            sent = False
            limited = False
            tokens = 0
            output_chars = 0
            try:
                key = settings.credentials[index]
                headers = {'Content-Type': 'application/json'}
                if key:
                    headers['Authorization'] = f'Bearer {key}'
                if target is not None:
                    await _prepare(replace(target, api_key=key))
                async with client.stream('POST', url, headers=headers, content=content, timeout=timeout) as response:
                    status = response.status_code
                    if status == 429:
                        raise _Failure(429, retry_after=response.headers.get('Retry-After'))
                    if status == 400:
                        if 'stream_options' in payload and b'stream_options' in await response.aread():
                            del payload['stream_options']
                            continue
                        if 'reasoning_effort' in payload:
                            del payload['reasoning_effort']
                            continue
                        if retry_tool:
                            retry_tool = False
                            continue
                    if stream and status in (400, 422) and b'stream' in (await response.aread()).lower():
                        raise _Failure(status, stream_rejected=True)
                    if not response.is_success:
                        raise _Failure(status if status in (400, 413, 422, 503, 504) else 502)
                    if stream:
                        async for part in _stream(response, native, settings.model):
                            sent = True
                            if part['choices']:
                                delta = part['choices'][0]['delta']
                                output_chars += len(delta.get('content') or '')
                                if delta.get('tool_calls'):
                                    output_chars += len(json.dumps(delta['tool_calls'], ensure_ascii=False))
                            else:
                                tokens = part['usage']['total_tokens']
                            yield part
                    else:
                        await response.aread()
                        result = _json_reply(response, native)
                        tokens = result.get('usage', {}).get('total_tokens', 0)
                        if not tokens:
                            message = result['choices'][0]['message']
                            tokens = max(1, (len(content) + len(json.dumps(message, ensure_ascii=False))) // 3)
                        sent = True
                        yield result
                    return
            except _Failure as exc:
                if sent or exc.status in (400, 413, 422):
                    raise
                if exc.status == 429:
                    limited = True
                    await _run_sync(partial(budget.rate_limited, exc.retry_after, event=event))
                else:
                    failure = exc.status
            except httpx.TimeoutException:
                if sent:
                    raise _Failure(504) from None
                if timeout < settings.slow_timeout:
                    timeout = settings.slow_timeout
                    if len(settings.credentials) == 1:
                        continue
                failure = 504
            except (httpx.HTTPError, ValueError, KeyError, TypeError, IndexError, AttributeError, OverflowError):
                if sent:
                    raise _Failure(502) from None
                failure = 502
            finally:
                # A partially delivered turn was already generated. Never replay it
                # or refund its reservation just because the consumer disconnected.
                with anyio.CancelScope(shield=True):
                    if sent:
                        tokens = tokens or max(1, (len(content) + output_chars) // 3)
                        await _run_sync(partial(budget.record_tokens, event, tokens))
                    elif not limited:
                        await _run_sync(partial(budget.release, event))
            excluded = excluded.union((index,))
            if len(excluded) == len(settings.credentials):
                raise _Failure(failure)


class _ChatStream(StreamingResponse):
    def __init__(self, first: dict, parts: AsyncGenerator[dict, None], meta: dict):
        self.parts = parts
        self.on_success = None
        super().__init__(self._events(first, meta), media_type='text/event-stream',
                         headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'})

    async def _events(self, first: dict, meta: dict) -> AsyncIterator[str]:
        try:
            yield 'data: ' + json.dumps({**meta, **first}) + '\n\n'
            async for part in self.parts:
                yield 'data: ' + json.dumps({**meta, **part}) + '\n\n'
        except _Failure as exc:
            yield 'data: ' + json.dumps(exc.body) + '\n\n'
        else:
            if self.on_success:
                self.on_success()
            yield 'data: [DONE]\n\n'
        finally:
            with anyio.CancelScope(shield=True):
                await self.parts.aclose()

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            with anyio.CancelScope(shield=True):
                await self.parts.aclose()


async def complete(body: dict, settings: Settings, *, target: Target | None = None) -> Response:
    """Resolve errors and retries before committing downstream HTTP headers."""
    parts = _responses(body, settings, target=target)
    meta = {'id': 'chatcmpl-' + uuid4().hex, 'model': settings.model, 'created': int(time()),
            'object': 'chat.completion.chunk' if body.get('stream') else 'chat.completion'}
    try:
        first = await anext(parts)
        if body.get('stream'):
            return _ChatStream(first, parts, meta)
        await parts.aclose()
        return JSONResponse({**meta, **first})
    except _Failure as exc:
        return JSONResponse(exc.body, status_code=exc.status)
