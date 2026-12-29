import asyncio
import json
from contextlib import asynccontextmanager
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

import httpx
from movie_metadata.llm_budget import budget_database
from movie_metadata.llm_chat import Settings
from movie_metadata.ollama_profiles import ReadinessError, Target
from movie_metadata.ollama_slots import OllamaBusy

import chat_transport


ASK = {'model': 'alias', 'messages': [{'role': 'user', 'content': 'Hi'}]}


class ProfileTransportTests(IsolatedAsyncioTestCase):
    def setUp(self):
        root = self.enterContext(TemporaryDirectory())
        self.enterContext(budget_database(Path(root) / 'budget.sqlite'))
        self.settings = Settings(api='ollama', base_url='https://local.test/v1', model='actual',
                                 num_ctx=8192, reasoning='none', timeout=1, slow_timeout=4)
        self.events = []
        self.target = Target('regex', 'home', False, self.settings.base_url, '', 'actual', 8192, 'none',
                             '15m', 1, 3, 30, max_parallel=2, queue_timeout=1)
        self.prepare = self.enterContext(patch.object(Target, 'prepare', autospec=True))
        self.prepare.side_effect = lambda target: self.events.append('prepare')
        self.reply = httpx.Response(200, json={'message': {'content': 'Hello'}})

        @asynccontextmanager
        async def slot(base_url, model, **options):
            self.options = options
            self.assertEqual((base_url, model), (self.settings.base_url, self.settings.model))
            self.events.append('enter')
            try:
                yield
            finally:
                self.events.append('exit')

        def handler(request):
            self.events.append('send')
            self.payload = json.loads(request.content)
            self.auth = request.headers.get('Authorization')
            return self.reply

        self.enterContext(patch.object(chat_transport, 'async_slot', slot))
        client = partial(httpx.AsyncClient, transport=httpx.MockTransport(handler))
        self.enterContext(patch.object(httpx, 'AsyncClient', client))

    async def test_preparation_and_native_request_share_slot(self):
        response = await chat_transport.complete(dict(ASK, keep_alive='1m'), self.settings, target=self.target)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.events, ['enter', 'prepare', 'send', 'exit'])
        self.assertEqual(self.payload['keep_alive'], '15m')
        self.assertEqual(self.options, {'max_parallel': 2, 'queue_timeout': 1})
        self.assertEqual(self.payload['options']['num_ctx'], 8192)
        self.assertFalse(self.payload['think'])

    async def test_reserved_key_used_for_both_probe_and_inference(self):
        settings = Settings(api='ollama', base_url=self.settings.base_url, model='actual', num_ctx=8192,
                            credentials=('a', 'b'), projects=('x', 'y'), rpm=1)
        self.prepare.side_effect = [RuntimeError('private'), None]
        response = await chat_transport.complete(ASK, settings, target=self.target)
        self.assertEqual(response.status_code, 200)
        self.assertEqual([call.args[0].api_key for call in self.prepare.call_args_list], ['a', 'b'])
        self.assertEqual(self.auth, 'Bearer b')
        self.assertEqual(self.target.api_key, '')

    async def test_rate_limited_probe_cools_project_before_inference(self):
        settings = Settings(api='ollama', base_url=self.settings.base_url, model='actual', num_ctx=8192,
                            credentials=('a', 'b', 'c'), projects=('x', 'x', 'y'), rpm=1)
        self.prepare.side_effect = [ReadinessError(httpx.Response(429, headers={'Retry-After': '60'})), None]
        response = await chat_transport.complete(ASK, settings, target=self.target)
        self.assertEqual(response.status_code, 200)
        self.assertEqual([call.args[0].api_key for call in self.prepare.call_args_list], ['a', 'c'])
        self.assertEqual(self.auth, 'Bearer c')
        self.assertEqual(self.events, ['enter', 'send', 'exit'])

    async def test_cancel_during_acquire_refunds_reservation(self):
        started = asyncio.Event()
        finish = Event()
        loop = asyncio.get_running_loop()
        budget = self.settings.budget
        acquire = budget.acquire

        def block(*args, **kwargs):
            reservation = acquire(*args, **kwargs)
            loop.call_soon_threadsafe(started.set)
            assert finish.wait(3)
            return reservation

        with patch.object(budget, 'acquire', block):
            task = asyncio.create_task(chat_transport.complete(ASK, self.settings, target=self.target))
            try:
                await asyncio.wait_for(started.wait(), 2)
                task.cancel()
            finally:
                finish.set()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertEqual(self.events, ['enter', 'exit'])
        self.assertIn('RPM=10', budget.remaining(0))

    async def test_generic_local_stream_holds_slot_until_consumer_closes(self):
        response = await chat_transport.complete(dict(ASK, stream=True), self.settings)
        self.assertIn('Hello', await anext(response.body_iterator))
        self.assertEqual(self.events, ['enter', 'send'])
        await response.body_iterator.aclose()
        self.assertEqual(self.events, ['enter', 'send', 'exit'])

    async def test_partial_profile_stream_timeout_is_not_replayed(self):
        class Interrupted(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b'{"message":{"content":"Hi"},"done":false}\n'
                raise httpx.ReadTimeout('private')

        self.reply = httpx.Response(200, stream=Interrupted())
        response = await chat_transport.complete(dict(ASK, stream=True), self.settings, target=self.target)
        chunks = [chunk async for chunk in response.body_iterator]
        self.assertIn('Hi', chunks[0])
        self.assertIn('504', chunks[-1])
        self.assertNotIn('private', str(chunks))
        self.assertEqual(self.events, ['enter', 'prepare', 'send', 'exit'])

    async def test_busy_or_unavailable_returns_sanitized_503_before_stream(self):
        self.prepare.side_effect = RuntimeError('private')
        with patch.object(chat_transport, 'async_slot', side_effect=OllamaBusy('private')):
            busy = await chat_transport.complete(ASK, self.settings, target=self.target)
        unavailable_response = await chat_transport.complete(dict(ASK, stream=True), self.settings, target=self.target)
        for response in (busy, unavailable_response):
            self.assertEqual(response.status_code, 503)
            self.assertNotIn(b'private', response.body)
        self.assertEqual(self.events, ['enter', 'exit'])

    async def test_cancel_during_prepare_waits_for_worker_before_releasing_slot(self):
        started = asyncio.Event()
        finish = Event()
        loop = asyncio.get_running_loop()

        def prepare(target):
            loop.call_soon_threadsafe(started.set)
            if finish.wait(3):
                self.events.append('prepared')

        self.prepare.side_effect = prepare
        task = asyncio.create_task(chat_transport.complete(ASK, self.settings, target=self.target))
        try:
            await asyncio.wait_for(started.wait(), 2)
            task.cancel()
            await asyncio.sleep(0)
            task.cancel()
            await asyncio.sleep(0)
            self.assertEqual(self.events, ['enter'])
        finally:
            finish.set()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(self.events, ['enter', 'prepared', 'exit'])
