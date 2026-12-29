"""Budgeted upstream chat requests with OpenAI JSON and SSE responses."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncGenerator, AsyncIterator
from time import time
from uuid import uuid4

import anyio
import httpx
from fastapi import Response
from fastapi.responses import JSONResponse, StreamingResponse
from movie_metadata.llm_chat import Settings


class _Failure(Exception):
    def __init__(self, status: int, *, stream_rejected: bool = False):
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
    json_mode = body.get('response_format') == {'type': 'json_object'}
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
        if body.get('keep_alive'):
            payload['keep_alive'] = body['keep_alive']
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


async def _stream(response: httpx.Response, native: bool) -> AsyncIterator[dict]:
    """Normalize NDJSON and SSE, including hosts returning a single JSON message."""
    if response.headers.get('content-type', '').startswith('application/json'):
        await response.aread()
        result = _json_reply(response, native)
        choice = result['choices'][0]
        choice['delta'] = _message(choice.pop('message'), False, True, 0)
        yield {'choices': [choice]}
        if 'usage' in result:
            yield {'choices': [], 'usage': result['usage']}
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
        if native:
            part = _message(data.get('message') or {}, True, True, offset)
            offset += len(part.get('tool_calls', ()))
            if part.get('content') or part.get('tool_calls'):
                has_output = True
                yield {'choices': [{'index': 0, 'delta': part, 'finish_reason': None}]}
            if data.get('done', 'message' in data):
                finished = True
                reason = 'tool_calls' if offset else data.get('done_reason') or 'stop'
                yield {'choices': [{'index': 0, 'delta': {}, 'finish_reason': reason}]}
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
            yield {'choices': [{'index': 0, 'delta': part, 'finish_reason': reason}]}
    if not finished or not has_output:
        raise _Failure(502)
    if usage:
        yield {'choices': [], 'usage': usage}


def _json_reply(response: httpx.Response, native: bool) -> dict:
    data = response.json()
    if data.get('error'):
        raise _Failure(502)
    choice = data if native else data['choices'][0]
    message = _message(choice['message'], native, False, 0)
    if not (message.get('content') or message.get('tool_calls') or message.get('refusal')):
        raise _Failure(502)
    reason = choice.get('done_reason' if native else 'finish_reason') or 'stop'
    if message.get('tool_calls'):
        reason = 'tool_calls'
    result = {'choices': [{'index': 0, 'message': message, 'finish_reason': reason}]}
    if usage := _usage(data, native):
        result['usage'] = usage
    return result


async def _responses(body: dict, settings: Settings) -> AsyncGenerator[dict, None]:
    try:
        url, payload = _request(body, settings)
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise _Failure(400) from exc
    headers = {'Content-Type': 'application/json'}
    if settings.api_key:
        headers['Authorization'] = f'Bearer {settings.api_key}'
    native = settings.api == 'ollama'
    stream = bool(payload.get('stream'))
    timeout = settings.timeout
    retry_tool = native and bool(payload.get('tools'))
    budget = settings.budget
    async with httpx.AsyncClient() as client:
        while True:
            content = json.dumps(payload, ensure_ascii=False, separators=(',', ':'))
            estimate = max(1, (len(content) + settings.result_chars) // 3)
            try:
                with anyio.CancelScope(shield=True):
                    _, event = await asyncio.to_thread(budget.acquire, estimate, wait=False)
            except RuntimeError as exc:
                raise _Failure(429) from exc
            sent = False
            limited = False
            tokens = 0
            output_chars = 0
            try:
                async with client.stream('POST', url, headers=headers, content=content, timeout=timeout) as response:
                    status = response.status_code
                    if status == 429:
                        await asyncio.to_thread(budget.rate_limited, response.headers.get('Retry-After'), event=event)
                        limited = True
                        raise _Failure(429)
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
                        async for part in _stream(response, native):
                            sent = True
                            if part['choices']:
                                delta = part['choices'][0]['delta']
                                output_chars += len(delta.get('content') or '')
                                if delta.get('tool_calls'):
                                    output_chars += len(json.dumps(delta['tool_calls'], ensure_ascii=False))
                            else:
                                tokens = part['usage']['total_tokens']
                            yield part
                        tokens = tokens or max(1, (len(content) + output_chars) // 3)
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
            except httpx.TimeoutException as exc:
                if sent or timeout >= settings.slow_timeout:
                    raise _Failure(504) from exc
                timeout = settings.slow_timeout
            except (httpx.HTTPError, ValueError, KeyError, TypeError, IndexError, AttributeError, OverflowError) as exc:
                raise _Failure(502) from exc
            finally:
                # A partially delivered turn was already generated. Never replay it
                # or refund its reservation just because the consumer disconnected.
                with anyio.CancelScope(shield=True):
                    if tokens:
                        await asyncio.to_thread(budget.record_tokens, event, tokens)
                    elif not sent and not limited:
                        await asyncio.to_thread(budget.release, event)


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

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            with anyio.CancelScope(shield=True):
                await self.parts.aclose()


async def complete(body: dict, settings: Settings) -> Response:
    """Resolve errors and retries before committing downstream HTTP headers."""
    parts = _responses(body, settings)
    meta = {'id': 'chatcmpl-' + uuid4().hex, 'model': body['model'], 'created': int(time()),
            'object': 'chat.completion.chunk' if body.get('stream') else 'chat.completion'}
    try:
        first = await anext(parts)
        if body.get('stream'):
            return _ChatStream(first, parts, meta)
        await parts.aclose()
        return JSONResponse({**meta, **first})
    except _Failure as exc:
        return JSONResponse(exc.body, status_code=exc.status)
