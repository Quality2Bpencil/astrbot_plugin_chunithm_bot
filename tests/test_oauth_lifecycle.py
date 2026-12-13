"""本地真实 HTTP 服务测试，不使用账号、授权码或落雪接口。"""
import ast
import asyncio
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import threading
import unittest
from unittest.mock import Mock
from urllib.request import urlopen

from flask import Flask, request
from werkzeug.serving import make_server


ROOT = Path(__file__).resolve().parents[1]
tree = ast.parse((ROOT / 'web_server.py').read_text(encoding='utf-8-sig'))
server_class = next(node for node in tree.body if isinstance(node, ast.ClassDef))
namespace = dict(Flask=Flask, request=request, make_server=make_server,
                 threading=threading, asyncio=asyncio, logger=Mock())
namespace['__name__'] = __name__
exec(compile(ast.Module(body=[server_class], type_ignores=[]), 'web_server.py', 'exec'), namespace)
OAuthWebServer = namespace['OAuthWebServer']


class FakeResources:
    db_file = 'test-only'

    def __init__(self):
        self.entered = threading.Event()
        self.release = threading.Event()
        self.release.set()
        self.calls = 0
        self.closed = False

    def decode(self, state):
        return 'test-user'

    async def handle_oauth(self, **kwargs):
        self.calls += 1
        self.entered.set()
        while not self.release.is_set():
            await asyncio.sleep(0.01)
        assert not self.closed, 'HTTP client closed before callback completed'
        return True

    def get_token(self, state):
        return {'access_token': 'test-only'}

    async def close(self):
        self.closed = True


def callback(port):
    with urlopen(f'http://127.0.0.1:{port}/?state=test&code=test', timeout=5) as response:
        return response.status


class LifecycleTests(unittest.TestCase):
    def test_stop_releases_port_and_new_instance_owns_callbacks(self):
        old = FakeResources()
        server = OAuthWebServer(old, port=0)
        server.start()
        port = server._server.server_port
        thread = server.server_thread
        try:
            server.start()
            self.assertIs(server.server_thread, thread)
            self.assertEqual(callback(port), 200)
        finally:
            server.stop()
        self.assertFalse(thread.is_alive())
        server.stop()
        old.closed = True
        new = FakeResources()
        replacement = OAuthWebServer(new, port=port)
        replacement.start()
        try:
            self.assertEqual(callback(port), 200)
            self.assertEqual(old.calls, 1)
            self.assertEqual(new.calls, 1)
        finally:
            replacement.stop()

    def test_terminate_drains_callback_before_closing_client(self):
        tree = ast.parse((ROOT / 'main.py').read_text(encoding='utf-8-sig'))
        cls = next(n for n in tree.body if isinstance(n, ast.ClassDef))
        method = next(n for n in cls.body if isinstance(n, ast.AsyncFunctionDef) and n.name == 'terminate')
        ns = {'asyncio': asyncio}
        exec(compile(ast.Module(body=[method], type_ignores=[]), 'main.py', 'exec'), ns)
        resources = FakeResources()
        resources.release.clear()
        server = OAuthWebServer(resources, port=0)
        server.start()
        port = server._server.server_port
        executor = ThreadPoolExecutor(1)
        future = executor.submit(callback, port)
        try:
            self.assertTrue(resources.entered.wait(3))

            async def run():
                bot = type('Bot', (), {})()
                bot.web_server, bot.res_mgr = server, resources
                bot._initialize_task = asyncio.create_task(asyncio.sleep(0))
                task = asyncio.create_task(ns['terminate'](bot))
                for _ in range(100):
                    if server._stopping.is_set():
                        break
                    await asyncio.sleep(0.01)
                self.assertTrue(server._stopping.is_set())
                await asyncio.sleep(0.15)
                self.assertFalse(task.done())
                self.assertFalse(resources.closed)
                with server.app.test_client() as client:
                    self.assertEqual(client.get('/?code=test&state=test').status_code, 503)
                resources.release.set()
                await asyncio.wait_for(task, 3)
                self.assertTrue(resources.closed)

            asyncio.run(run())
            self.assertEqual(future.result(timeout=3), 200)
            self.assertIsNone(server._server)
        finally:
            resources.release.set()
            server.stop()
            executor.shutdown(wait=True)

    def test_stop_before_start_is_safe(self):
        server = OAuthWebServer(FakeResources(), port=0)
        server.stop()
        server.start()
        try:
            self.assertEqual(callback(server._server.server_port), 200)
        finally:
            server.stop()


if __name__ == '__main__':
    unittest.main()
