"""落雪 HTTP 连接复用、限速与只读请求重试。"""

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import logging
import math
from threading import Lock
import time
from urllib.parse import urlsplit

import aiohttp


class LxnsClient:
    def __init__(self, logger=None):
        self.logger = logger or logging.getLogger(__name__)
        self._session = None
        self._loop = None
        self._closed = False
        self._rate_lock = Lock()
        self._next_request = 0.0

    async def _wait_for_slot(self):
        # 官方按 IP 限制 5 次/秒；本实例的查询和回调共用限速器。
        while True:
            with self._rate_lock:
                now = time.monotonic()
                delay = self._next_request - now
                if delay <= 0:
                    self._next_request = now + 0.21
                    return
            await asyncio.sleep(delay)

    @asynccontextmanager
    async def _session_scope(self, isolated):
        if self._closed:
            raise RuntimeError("落雪 HTTP 客户端已关闭")
        # Flask 回调通过 asyncio.run 使用短生命周期的独立事件循环。
        if isolated:
            async with aiohttp.ClientSession(cookie_jar=aiohttp.DummyCookieJar()) as session:
                yield session
            return
        loop = asyncio.get_running_loop()
        if self._loop is not None and self._loop is not loop:
            raise RuntimeError("落雪 HTTP 会话不能跨事件循环使用")
        if self._session is None or self._session.closed:
            self._loop = loop
            self._session = aiohttp.ClientSession(
                connector=aiohttp.TCPConnector(limit=20, limit_per_host=10, ttl_dns_cache=300),
                cookie_jar=aiohttp.DummyCookieJar(),
            )
        yield self._session

    async def close(self):
        self._closed = True
        if self._session is not None and not self._session.closed:
            await self._session.close()

    @staticmethod
    def _retry_delay(value):
        if not value:
            return 1.0
        try:
            delay = float(value)
        except ValueError:
            try:
                moment = parsedate_to_datetime(value)
                if moment.tzinfo is None:
                    moment = moment.replace(tzinfo=timezone.utc)
                delay = (moment - datetime.now(timezone.utc)).total_seconds()
            except (TypeError, ValueError, OverflowError):
                return 1.0
        # 超出交互查询的等待预算时直接返回限流错误，不提前重试。
        return max(0.0, delay) if math.isfinite(delay) else 1.0

    async def request_json(self, method, url, *, total_time=10, headers=None,
                           data=None, params=None, isolated=False):
        method = method.upper()
        attempts = 2 if method == "GET" else 1
        endpoint = urlsplit(url).path
        timeout = aiohttp.ClientTimeout(total=total_time, sock_connect=min(5, total_time))
        async with self._session_scope(isolated) as session:
            for attempt in range(attempts):
                await self._wait_for_slot()
                started = time.monotonic()
                try:
                    async with session.request(
                        method, url, headers=headers, data=data, params=params,
                        timeout=timeout, allow_redirects=False,
                    ) as response:
                        status = response.status
                        retry_delay = self._retry_delay(response.headers.get("Retry-After"))
                        retryable = status in (429, 500, 502, 503, 504)
                        if retryable and attempt + 1 < attempts and retry_delay <= 5:
                            # 退出响应上下文后再等待，及时释放连接。
                            payload = None
                        else:
                            try:
                                payload = await response.json(content_type=None)
                            except (ValueError, UnicodeError):
                                if status == 200:
                                    raise
                                payload = {}
                            if status != 200:
                                self.logger.warning(f"落雪请求失败 {method} {endpoint}: HTTP {status}")
                            return status, payload
                    self.logger.warning(
                        f"落雪请求 {method} {endpoint}: HTTP {status}，{retry_delay:.1f}秒后重试一次"
                    )
                    await asyncio.sleep(retry_delay)
                except (asyncio.TimeoutError, aiohttp.ClientConnectionError, aiohttp.ClientPayloadError) as exc:
                    self.logger.warning(
                        f"落雪请求失败 {method} {endpoint}: {type(exc).__name__}，"
                        f"耗时 {time.monotonic() - started:.2f}秒，第 {attempt + 1}/{attempts} 次"
                    )
                    if attempt + 1 >= attempts or isinstance(exc, aiohttp.ClientSSLError):
                        raise
                    await asyncio.sleep(0.5)
        raise RuntimeError("落雪请求未完成")
