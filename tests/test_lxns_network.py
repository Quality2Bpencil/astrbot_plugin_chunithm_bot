"""Run: python -m unittest discover -s tests -p test_lxns_network.py -v"""
import ast
import asyncio
from contextlib import asynccontextmanager
import json
import math
from pathlib import Path
from threading import Lock
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

import aiohttp

from lxns_client import LxnsClient


def load_resource_methods():
    # Test the actual methods without importing AstrBot or constructing its database/assets.
    path = Path(__file__).resolve().parents[1] / 'resource_manager.py'
    tree = ast.parse(path.read_text(encoding='utf-8-sig'))
    cls = next(node for node in tree.body if isinstance(node, ast.ClassDef))
    names = {'_normalize_qq', '_query_error', '_is_query_error', '_valid_token_response',
             '_request_token', '_exchange_code', '_refresh_access_token', '_user_token_lock',
             'get_access_token', '_get_access_token_locked', 'get_from_developer_api',
             'handle_oauth', '_handle_oauth_locked', 'fetch_from_api'}
    cls.body = [node for node in cls.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                and node.name in names]
    namespace = dict(asyncio=asyncio, aiohttp=aiohttp, time=time, math=math, json=json,
                     asynccontextmanager=asynccontextmanager, Lock=Lock, logger=Mock())
    exec(compile(ast.Module(body=[cls], type_ignores=[]), str(path), 'exec'), namespace)
    return namespace['ResourceManager']


ResourceMethods = load_resource_methods()


class Response:
    def __init__(self, status=200, payload=None, headers=None, error=None):
        self.status = status
        self.headers = headers or {}
        self.payload = payload
        self.error = error

    async def __aenter__(self):
        if self.error:
            raise self.error
        return self

    async def __aexit__(self, *args):
        pass

    async def json(self, **kwargs):
        if isinstance(self.payload, Exception):
            raise self.payload
        return self.payload


class NetworkTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.client = LxnsClient(Mock())
        self.session = Mock(closed=False)
        self.client._session = self.session
        self.client._loop = asyncio.get_running_loop()
        self.client._wait_for_slot = AsyncMock()

    async def test_get_timeout_retries_once(self):
        self.session.request.side_effect = [Response(error=asyncio.TimeoutError()), Response(payload={'ok': 1})]
        with patch('lxns_client.asyncio.sleep', new_callable=AsyncMock):
            self.assertEqual(await self.client.request_json('GET', 'https://example.test/data'), (200, {'ok': 1}))
        self.assertEqual(self.session.request.call_count, 2)

    async def test_get_exhaustion(self):
        self.session.request.side_effect = lambda *a, **k: Response(error=asyncio.TimeoutError())
        with patch('lxns_client.asyncio.sleep', new_callable=AsyncMock):
            with self.assertRaises(asyncio.TimeoutError):
                await self.client.request_json('GET', 'https://example.test/data')
        self.assertEqual(self.session.request.call_count, 2)

    async def test_post_timeout_never_retries(self):
        self.session.request.return_value = Response(error=asyncio.TimeoutError())
        with self.assertRaises(asyncio.TimeoutError):
            await self.client.request_json('POST', 'https://example.test/token')
        self.assertEqual(self.session.request.call_count, 1)

    async def test_retry_after(self):
        self.session.request.side_effect = [Response(429, headers={'Retry-After': '2'}), Response(payload={})]
        with patch('lxns_client.asyncio.sleep', new_callable=AsyncMock) as sleep:
            self.assertEqual((await self.client.request_json('GET', 'https://example.test/data'))[0], 200)
            sleep.assert_awaited_once_with(2.0)

    async def test_long_retry_after_does_not_retry_early(self):
        self.session.request.return_value = Response(429, {}, {'Retry-After': '60'})
        self.assertEqual((await self.client.request_json('GET', 'https://example.test/data'))[0], 429)
        self.assertEqual(self.session.request.call_count, 1)

    async def test_status_retry_policy(self):
        for method, status, expected in [('GET', 503, 2), ('GET', 401, 1), ('GET', 403, 1),
                                         ('GET', 404, 1), ('POST', 503, 1), ('POST', 429, 1)]:
            with self.subTest(method=method, status=status):
                self.session.request.reset_mock()
                self.session.request.return_value = Response(status, {})
                with patch('lxns_client.asyncio.sleep', new_callable=AsyncMock):
                    result = await self.client.request_json(method, 'https://example.test/api')
                self.assertEqual(result[0], status)
                self.assertEqual(self.session.request.call_count, expected)

    async def test_invalid_json_does_not_retry(self):
        self.session.request.return_value = Response(payload=ValueError('bad json'))
        with self.assertRaises(ValueError):
            await self.client.request_json('GET', 'https://example.test/data')
        self.assertEqual(self.session.request.call_count, 1)

    async def test_cancellation_propagates(self):
        self.session.request.return_value = Response(error=asyncio.CancelledError())
        with self.assertRaises(asyncio.CancelledError):
            await self.client.request_json('GET', 'https://example.test/data')
        self.assertEqual(self.session.request.call_count, 1)

    async def test_reuses_session_and_closes(self):
        client = LxnsClient()
        async with client._session_scope(False) as first:
            async with client._session_scope(False) as second:
                self.assertIs(first, second)
        await client.close()
        self.assertTrue(first.closed)
        with self.assertRaises(RuntimeError):
            async with client._session_scope(False):
                pass

    async def test_callback_loop_uses_and_closes_independent_session(self):
        client = LxnsClient()
        async with client._session_scope(False) as pooled:
            async def isolated():
                async with client._session_scope(True) as other:
                    self.assertIsNot(other, pooled)
                return other.closed
            self.assertTrue(await asyncio.to_thread(lambda: asyncio.run(isolated())))
            self.assertFalse(pooled.closed)
        await client.close()

    async def test_rate_limit_spaces_concurrent_starts(self):
        client = LxnsClient()
        async def slot():
            await client._wait_for_slot()
            return time.monotonic()
        starts = sorted(await asyncio.gather(*(slot() for _ in range(4))))
        self.assertTrue(all(b - a >= 0.19 for a, b in zip(starts, starts[1:])))


class ResourceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.r = ResourceMethods()
        self.r._token_refresh_locks = {}
        self.r.oauth_app = {}
        self.r.developer_api_key = 'test-developer-key'
        self.r._http = SimpleNamespace(request_json=AsyncMock())
        self.token = {'access_token': 'old', 'refresh_token': 'old-refresh', 'token_type': 'Bearer',
                      'expires_in': 900, 'expires_at': time.time() + 900}
        self.r.get_token = lambda qq: dict(self.token)
        def save(qq, data):
            self.token = dict(data)
            return True
        self.r.save_token = Mock(side_effect=save)

    async def test_valid_token_reused(self):
        self.assertEqual((await self.r.get_access_token('123'))['access_token'], 'old')
        self.r._http.request_json.assert_not_awaited()

    async def test_concurrent_refresh_once_and_rotated_token_saved(self):
        self.token['expires_at'] = 0
        async def refresh(*args, **kwargs):
            await asyncio.sleep(0.02)
            return 200, {'access_token': 'new', 'refresh_token': 'new-refresh',
                         'token_type': 'Bearer', 'expires_in': 900}
        self.r._http.request_json.side_effect = refresh
        results = await asyncio.gather(*(self.r.get_access_token('123') for _ in range(5)))
        self.assertTrue(all(r['access_token'] == 'new' for r in results))
        self.r._http.request_json.assert_awaited_once()
        self.assertEqual(self.token['refresh_token'], 'new-refresh')

    async def test_refresh_timeout_does_not_save_or_retry(self):
        self.token['expires_at'] = 0
        self.r._http.request_json.side_effect = asyncio.TimeoutError()
        result = await self.r.get_access_token('123')
        self.assertEqual(result['_error']['code'], 'auth_refresh_failed')
        self.r._http.request_json.assert_awaited_once()
        self.r.save_token.assert_not_called()

    async def test_missing_rotated_refresh_token_rejected(self):
        self.token['expires_at'] = 0
        self.r._http.request_json.return_value = (200, {'access_token': 'new', 'expires_in': 900, 'token_type': 'Bearer'})
        result = await self.r.get_access_token('123')
        self.assertTrue(self.r._is_query_error(result))
        self.r.save_token.assert_not_called()

    async def test_flat_oauth_error(self):
        self.token['expires_at'] = 0
        self.r._http.request_json.return_value = (400, {'error': 'invalid_grant', 'error_description': 'expired'})
        result = await self.r.get_access_token('123')
        self.assertEqual(result['_error']['code'], 'auth_expired')
        self.r.save_token.assert_not_called()

    async def test_save_failure_is_not_reported_as_success(self):
        self.token['expires_at'] = 0
        self.r.save_token = Mock(return_value=False)
        self.r._http.request_json.return_value = (200, {
            'access_token': 'new', 'refresh_token': 'new-refresh', 'token_type': 'Bearer', 'expires_in': 900})
        self.assertEqual((await self.r.get_access_token('123'))['_error']['code'], 'auth_save_failed')

    async def test_callback_exchange_is_isolated(self):
        self.r._http.request_json.return_value = (200, self.token)
        await self.r._exchange_code('test-code')
        self.assertTrue(self.r._http.request_json.call_args.kwargs['isolated'])

    async def test_cancelled_waiter_does_not_leak_lock(self):
        async with self.r._user_token_lock('123'):
            waiter = asyncio.create_task(self.r.get_access_token('123'))
            await asyncio.sleep(0)
            waiter.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await waiter
        self.assertEqual((await self.r.get_access_token('123'))['access_token'], 'old')

    async def test_query_errors_and_success(self):
        for status, code in [(401, 'api_unauthorized'), (403, 'api_forbidden'),
                             (429, 'api_rate_limited'), (404, 'account_not_found')]:
            self.r._http.request_json.return_value = (status, {})
            result = await self.r.get_from_developer_api('https://example.test/player', return_error=True)
            self.assertEqual(result['_error']['code'], code)
        self.r._http.request_json.return_value = (200, {'success': True, 'data': []})
        self.assertEqual(await self.r.get_from_developer_api('https://example.test/scores'), [])
        self.r._http.request_json.side_effect = asyncio.TimeoutError()
        result = await self.r.get_from_developer_api('https://example.test/player', return_error=True)
        self.assertEqual(result['_error']['code'], 'api_timeout')
        self.assertIsNone(await self.r.get_from_developer_api('https://example.test/player'))

    async def test_failed_song_refresh_keeps_existing_library(self):
        self.r.songs = [{'id': 1}]
        self.r.song_map = {1: self.r.songs[0]}
        self.r._http.request_json.side_effect = asyncio.TimeoutError()
        await self.r.fetch_from_api()
        self.assertEqual(self.r.songs, [{'id': 1}])
        self.assertEqual(self.r.song_map, {1: {'id': 1}})


if __name__ == '__main__':
    unittest.main()
