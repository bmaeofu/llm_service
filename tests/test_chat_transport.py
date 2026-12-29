import asyncio
import json
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

import httpx
from movie_metadata.llm_budget import budget_database
from movie_metadata.llm_chat import Settings

from chat_transport import complete


ASK = {"model": "chat-0", "messages": [{"role": "user", "content": "Hi"}]}
TOOL = {"type": "function", "function": {"name": "search", "parameters": {"type": "object"}}}
ANSWER = {"choices": [{"message": {"role": "assistant", "content": "Hello"}}]}


async def frames(response):
    chunks = [line async for line in response.body_iterator]
    assert chunks[-1] == 'data: [DONE]\n\n'
    return [json.loads(chunk.removeprefix('data: ')) for chunk in chunks[:-1]]


class ChatTransportTests(IsolatedAsyncioTestCase):
    def setUp(self):
        root = self.enterContext(TemporaryDirectory())
        self.enterContext(budget_database(Path(root) / 'budget.sqlite'))
        self.requests = []
        self.replies = []
        self.settings = Settings(base_url="https://provider.test", api_key="server-key", model="actual",
                                 reasoning="none", num_ctx=2048, timeout=1, slow_timeout=4, rpd=1)

        def handler(request):
            self.requests.append(request)
            reply = self.replies.pop(0)
            if isinstance(reply, Exception):
                raise reply
            return reply

        self.enterContext(patch.object(httpx, 'AsyncClient', partial(httpx.AsyncClient, transport=httpx.MockTransport(handler))))

    async def test_distinct_credential_failover_and_usage(self):
        settings = Settings(base_url='https://keys.test', model='actual', credentials=('a', 'b', 'c'),
                            projects=('x', 'y', 'z'), rpm=1, tpm=3000)
        self.replies = [httpx.Response(401, text='private'), httpx.Response(429, headers={'Retry-After': '60'}),
                        httpx.Response(200, json={'choices': [{'message': {'content': 'ok'}, 'finish_reason': 'length'}],
                                                  'usage': {'total_tokens': 9}})]
        response = await complete(ASK, settings)
        self.assertEqual([r.headers['Authorization'] for r in self.requests], ['Bearer a', 'Bearer b', 'Bearer c'])
        data = json.loads(response.body)
        self.assertEqual(data['model'], 'actual')
        self.assertEqual(data['choices'][0]['finish_reason'], 'length')
        self.assertIn('TPM=2991', settings.budget.remaining(2))
        self.assertIn('RPM=1', settings.budget.remaining(0))
        self.replies = [httpx.Response(503, text='private')]
        failed = await complete(ASK, settings)
        self.assertEqual(failed.status_code, 503)
        self.assertNotIn(b'private', failed.body)
        self.assertEqual(len(self.requests), 4)
        self.assertEqual(self.requests[-1].headers['Authorization'], 'Bearer a')

    async def test_network_and_service_errors_rotate_before_stream(self):
        settings = Settings(base_url='https://keys.test', model='actual', credentials=('a', 'b', 'c'),
                            projects=('x', 'y', 'z'), rpm=1)
        self.replies = [httpx.ConnectError('private'), httpx.Response(503, text='private'),
                        httpx.Response(200, json={**ANSWER, 'model': 'resolved'})]
        parts = await frames(await complete(dict(ASK, stream=True), settings))
        self.assertEqual(parts[0]['model'], 'resolved')
        self.assertEqual([r.headers['Authorization'] for r in self.requests], ['Bearer a', 'Bearer b', 'Bearer c'])
        self.assertIn('RPM=1', settings.budget.remaining(0))
        self.assertIn('RPM=1', settings.budget.remaining(1))
        self.assertIn('RPM=0', settings.budget.remaining(2))

    async def test_unsupported_format_never_reaches_provider(self):
        response = await complete(dict(ASK, response_format={'type': 'xml'}), self.settings)
        self.assertEqual(response.status_code, 422)
        self.assertFalse(self.requests)
        self.assertIn('RPD=1', self.settings.budget.remaining(0))

    async def test_redirect_never_receives_key(self):
        self.replies = [httpx.Response(307, headers={'location': 'https://other.test/collect'})]
        response = await complete(ASK, self.settings)
        self.assertEqual(response.status_code, 502)
        self.assertEqual(len(self.requests), 1)

    async def test_parallel_requests_share_only_project_capacity(self):
        for projects in (('x', 'y', 'z'), ('x', 'x', 'x'), ('x',)):
            capacity = len(set(projects))
            settings = Settings(base_url='https://keys.test', model=str(projects),
                                credentials=('a', 'b', 'c')[:len(projects)], projects=projects, rpm=1)
            ready, release = asyncio.Event(), asyncio.Event()
            seen = set()

            async def block(request):
                seen.add(request.headers['Authorization'])
                if len(seen) == capacity:
                    ready.set()
                await release.wait()
                return httpx.Response(200, json=ANSWER)

            client = partial(httpx.AsyncClient, transport=httpx.MockTransport(block))
            with patch.object(httpx, 'AsyncClient', client):
                group = asyncio.gather(*(complete(ASK, settings) for _ in range(capacity)))
                try:
                    await asyncio.wait_for(ready.wait(), 3)
                    response = await asyncio.wait_for(complete(ASK, settings), 2)
                    self.assertEqual(response.status_code, 429)
                    self.assertEqual(len(seen), capacity)
                finally:
                    release.set()
                    results = await group
                self.assertTrue(all(result.status_code == 200 for result in results))

    async def test_partial_stream_charged_without_replay(self):
        settings = Settings(base_url='https://keys.test', model='actual', credentials=('a', 'b'),
                            projects=('x', 'y'), rpm=1, tpm=3000)
        self.replies = [httpx.Response(200, text='data: {"choices":[{"delta":{"content":"hi"}}]}\n\n')]
        response = await complete(dict(ASK, stream=True), settings)
        self.assertIn('"model": "actual"', await anext(response.body_iterator))
        await response.body_iterator.aclose()
        self.assertEqual(len(self.requests), 1)
        self.assertIn('RPM=0', settings.budget.remaining(0))
        charged = (len(self.requests[0].content) + len('hi')) // 3
        self.assertIn(f'TPM={3000 - charged}', settings.budget.remaining(0))

    async def test_server_options_and_independent_retry_budgets(self):
        self.replies = [httpx.Response(400, text='server-key'), httpx.ReadTimeout('secret'),
                        httpx.Response(200, json={**ANSWER, 'usage': {'total_tokens': 7}})]
        body = dict(ASK, api_key='caller-key', base_url='https://caller.test', options={'num_ctx': 5000},
                    temperature=0.3, max_tokens=50, reasoning_effort='high', keep_alive='1m')
        response = await complete(body, self.settings)
        self.assertEqual(json.loads(response.body)['choices'][0]['message']['content'], 'Hello')
        self.assertEqual([r.extensions['timeout']['read'] for r in self.requests], [1, 1, 4])
        self.assertEqual(json.loads(self.requests[0].content)['reasoning_effort'], 'none')
        last = self.requests[-1]
        self.assertEqual(str(last.url), 'https://provider.test/v1/chat/completions')
        self.assertEqual(last.headers['Authorization'], 'Bearer server-key')
        self.assertEqual(json.loads(last.content), dict(ASK, model='actual', temperature=0.3, max_tokens=50))
        self.assertEqual((await complete(ASK, self.settings)).status_code, 429)

    async def test_ollama_tool_history_and_json_usage(self):
        self.settings = Settings(api='ollama', base_url='http://local.test/v1/', model='qwen',
                                 num_ctx=8192, reasoning='none', tpm=3000)
        call = {'id': 'a', 'type': 'function', 'function': {'name': 'search', 'arguments': '{"q":"abc"}'}}
        history = [*ASK['messages'], {'role': 'assistant', 'content': None, 'tool_calls': [call]},
                   {'role': 'tool', 'tool_call_id': 'a', 'content': 'results'}]
        native = {'function': {'name': 'search', 'arguments': {'q': 'abc'}}}
        self.replies = [httpx.Response(400), httpx.Response(200, json={
            'message': {'role': 'assistant', 'tool_calls': [native]}, 'done': True,
            'prompt_eval_count': 10, 'eval_count': 5})]
        response = await complete(dict(ASK, messages=history, tools=[TOOL], keep_alive='5m', max_tokens=15), self.settings)
        self.assertEqual(str(self.requests[-1].url), 'http://local.test/api/chat')
        sent = json.loads(self.requests[-1].content)
        self.assertEqual(sent['messages'][1]['tool_calls'], [native])
        self.assertEqual(sent['messages'][2], {'role': 'tool', 'tool_name': 'search', 'content': 'results'})
        self.assertEqual(sent['options'], {'num_ctx': 8192, 'temperature': 0.2, 'num_predict': 15})
        self.assertFalse(sent['think'])
        self.assertNotIn('keep_alive', sent)
        result = json.loads(response.body)
        tool = result['choices'][0]['message']['tool_calls'][0]
        self.assertTrue(tool['id'])
        self.assertEqual(json.loads(tool['function']['arguments']), {'q': 'abc'})
        self.assertEqual(result['usage'], {'prompt_tokens': 10, 'completion_tokens': 5, 'total_tokens': 15})
        self.assertIn('TPM=2985', self.settings.budget.remaining(0))

    async def test_json_object_mode_uses_upstream_dialect(self):
        message = {'role': 'assistant', 'content': '{"genre":"drama"}'}
        body = dict(ASK, response_format={'type': 'json_object'})
        for api in ('openai', 'ollama'):
            with self.subTest(api=api):
                settings = Settings(api=api, model=api, base_url='https://provider.test')
                reply = {'message': message}
                self.replies = [httpx.Response(200, json=reply if api == 'ollama' else {'choices': [reply]})]
                response = await complete(body, settings)
                sent = json.loads(self.requests[-1].content)
                self.assertEqual(json.loads(response.body)['choices'][0]['message'], message)
                if api == 'ollama':
                    self.assertEqual(sent['format'], 'json')
                    self.assertNotIn('response_format', sent)
                else:
                    self.assertEqual(sent['response_format'], body['response_format'])
                    self.assertNotIn('format', sent)

    async def test_native_stream_converts_multiple_tools_and_final_usage(self):
        self.settings.api = 'ollama'
        call = {'function': {'name': 'search', 'arguments': {}}}
        parts = [{'message': {'content': 'Hi', 'thinking': 'private'}, 'done': False},
                 {'message': {'tool_calls': [call]}, 'done': False},
                 {'message': {'tool_calls': [call]}, 'done': False},
                 {'done': True, 'prompt_eval_count': 4, 'eval_count': 5}]
        self.replies = [httpx.Response(200, text='\n'.join(map(json.dumps, parts)))]
        events = await frames(await complete(dict(ASK, stream=True, tools=[TOOL]), self.settings))
        self.assertEqual(events[0]['choices'][0]['delta']['content'], 'Hi')
        self.assertNotIn('private', str(events))
        calls = [e['choices'][0]['delta']['tool_calls'][0] for e in events[1:3]]
        self.assertEqual([c['index'] for c in calls], [0, 1])
        self.assertNotEqual(calls[0]['id'], calls[1]['id'])
        self.assertEqual(events[-1]['usage']['total_tokens'], 9)
        self.assertEqual(events[-2]['choices'][0]['finish_reason'], 'tool_calls')

    async def test_openai_stream_preserves_argument_fragments_and_usage(self):
        fragment = {'index': 0, 'id': 'a', 'function': {'name': 'search', 'arguments': '{'}}
        parts = [{'choices': [{'delta': {'tool_calls': [fragment]}}]},
                 {'choices': [{'delta': {'tool_calls': [{'index': 0, 'function': {'arguments': '}'}}]},
                               'finish_reason': 'tool_calls'}]}, {'choices': [], 'usage': {'total_tokens': 11}}]
        stream = ''.join(f'data: {json.dumps(part)}\n\n' for part in parts) + 'data: [DONE]\n\n'
        self.replies = [httpx.Response(400, text='unsupported stream_options'), httpx.Response(200, text=stream)]
        events = await frames(await complete(dict(ASK, stream=True, tools=[TOOL]), self.settings))
        self.assertNotIn('stream_options', json.loads(self.requests[-1].content))
        self.assertEqual(events[0]['choices'][0]['delta']['tool_calls'], [fragment])
        self.assertEqual(events[1]['choices'][0]['delta']['tool_calls'][0]['function']['arguments'], '}')
        self.assertEqual(events[-1]['usage']['total_tokens'], 11)

    async def test_non_streaming_provider_when_stream_requested(self):
        self.replies = [httpx.Response(200, text=json.dumps(ANSWER, indent=2), headers={'Content-Type': 'application/json'})]
        events = await frames(await complete(dict(ASK, stream=True), self.settings))
        self.assertEqual(events[0]['choices'][0]['delta']['content'], 'Hello')

    async def test_only_stream_rejection_allows_plain_retry(self):
        for status, reason in ((400, 'Stream unsupported'), (422, 'stream disabled'), (400, 'bad request')):
            with self.subTest(status=status, reason=reason):
                self.settings.reasoning = ''
                self.replies = [httpx.Response(status, text=f'{reason} server-key')]
                response = await complete(dict(ASK, stream=True), self.settings)
                self.assertEqual(response.status_code, status)
                self.assertEqual(b'stream' in response.body, 'stream' in reason.lower())
                self.assertNotIn(b'server-key', response.body)

    async def test_rate_limit_releases_slot_and_publishes_cooldown_without_leaks(self):
        self.replies = [httpx.Response(429, text='server-key', headers={'Retry-After': '60'})]
        response = await complete(dict(ASK, stream=True), self.settings)
        self.assertEqual(response.status_code, 429)
        self.assertNotIn(b'server-key', response.body)
        self.assertFalse(self.settings.budget.available())
        self.assertIn('RPD=1', self.settings.budget.remaining(0))
        self.assertEqual((await complete(ASK, self.settings)).status_code, 429)

    async def test_no_retry_after_partial_stream_and_no_upstream_error_details(self):
        self.replies = [httpx.Response(200, text='data: {"choices":[{"delta":{"content":"hi"}}]}\n\n'
                                                 'data: {"error":{"message":"server-key"}}\n\n')]
        response = await complete(dict(ASK, stream=True), self.settings)
        chunks = [chunk async for chunk in response.body_iterator]
        self.assertIn('error', chunks[-1])
        self.assertNotIn('server-key', str(chunks))
        self.assertNotIn('[DONE]', str(chunks))

    async def test_truncated_stream_is_not_a_success(self):
        self.replies = [httpx.Response(200, text='data: {"choices":[{"delta":{"content":"hi"}}]}\n\n')]
        response = await complete(dict(ASK, stream=True), self.settings)
        chunks = [chunk async for chunk in response.body_iterator]
        self.assertIn('error', chunks[-1])
        self.assertNotIn('[DONE]', str(chunks))

    async def test_tool_history_requires_known_call_id(self):
        self.settings.api = 'ollama'
        body = dict(ASK, messages=[{'role': 'tool', 'tool_call_id': 'unknown', 'content': 'results'}])
        self.assertEqual((await complete(body, self.settings)).status_code, 400)
        self.assertFalse(self.requests)

    async def test_timeout_and_invalid_provider_reply_are_sanitized(self):
        self.replies = [httpx.ReadTimeout('server-key'), httpx.ReadTimeout('server-key'),
                        httpx.Response(200, text='server-key')]
        for status in (504, 502):
            response = await complete(ASK, self.settings)
            self.assertEqual(response.status_code, status)
            self.assertNotIn(b'server-key', response.body)
