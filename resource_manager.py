import aiohttp
import asyncio
import json
from tempfile import NamedTemporaryFile
import random
import math
import re
from decimal import Decimal, InvalidOperation
from pathlib import Path
from astrbot.api import logger
from enum import Enum
import time
import sqlite3
from threading import Lock
from contextlib import asynccontextmanager
from .lxns_client import LxnsClient

class ResourceManager:
    """资源管理器：负责歌曲数据的加载"""
    DIFFICULTY_NAMES = ("BASIC", "ADVANCED", "EXPERT", "MASTER", "ULTIMA")
    
    def __init__(self, plugin_name: str, data_root: Path):
        """
        Args:
            plugin_name: 插件名，用于创建插件专属目录
            data_root: AstrBot 数据根目录
        """
        self._http = LxnsClient(logger)
        self._jacket_session = None
        self._jacket_session_loop = None
        self._jacket_semaphore = None
        self._jacket_tasks = {}
        self._token_refresh_locks = {}
        self.plugin_dir = data_root / "plugin_data" / plugin_name
        self.plugin_dir.mkdir(parents=True, exist_ok=True)
        self.help_image = self.plugin_dir / "help_image.png"
        self.songs_file = self.plugin_dir / "songs.json"
        self.songs = []
        self.song_map = {}
        self.playable_song_map = {}
        self._refresh_lock = asyncio.Lock()
        self.version_map = {0: "UNKNOWN"}
        self.temp_dir = self.plugin_dir / "temp_images"
        self.temp_dir.mkdir(exist_ok=True)
        self.jackets_dir = self.plugin_dir / "jackets"
        self.jackets_dir.mkdir(exist_ok=True)  # 确保目录存在
        
        # 数据库配置
        self.db_file = self.plugin_dir / "user_data.db"
        self.db_lock = Lock()  # 线程锁，防止并发冲突
        self.init_db()

        self.developer_api_key = ""
        self.oauth_app = {}
        self.config_file = self.plugin_dir / "config.json"
        self.version_abbr_map = {
            10000: "ORI",
            10500: "ORI+",
            11000: "AIR",
            11500: "AIR+",
            12000: "STAR",
            12500: "STAR+",
            13000: "AMZ",
            13500: "AMZ+",
            14000: "CRY",
            14500: "CRY+",
            15000: "PARA",
            15500: "PARA×",
            20000: "NEW",
            20500: "NEW+",
            21000: "SUN",
            21500: "SUN+",
            22000: "LMN",
            22500: "LMN+",
            23000: "VRS",
            24000: "XVRS",
            24500: "XVX"
        }
        self.genre_abbr_map = {
            "流行 & 动漫": "P&A",
            "niconico": "nico",
            "东方Project": "东方",
            "其他游戏": "其他",
            "彩绿": "彩绿",
            "音击舞萌": "击舞",
            "原创": "原创"
        }
        self.fullcombo_rank = {
            "alljusticecritical": 3,
            "alljustice": 2,
            "fullcombo": 1,
            None: 0
        }
        self.level_map = {}
        self.generate_level_map()
        self.version_abbr = {
            10000: ["origin", "ori"],
            10500: ["origin plus", "ori plus", "origin+", "ori+"],
            11000: ["air"],
            11500: ["air plus", "air+"],
            12000: ["star"],
            12500: ["star plus", "star+"],
            13000: ["amazon", "ama", "amz", "amaz"],
            13500: ["amazon plus", "ama plus", "amz plus", "amaz plus", "amazon+", "amz+", "ama+", "amaz+"],
            14000: ["crystal", "cry"],
            14500: ["crystal plus", "cry plus", "crystal+", "cry+"],
            15000: ["paradise", "para"],
            15500: ["paradise lost", "para lost", "paradisex", "parax", "pl"],
            20000: ["new"],
            20500: ["new plus", "new+"],
            21000: ["sun"],
            21500: ["sun plus", "sun+"],
            22000: ["luminous", "lmn", "lum"],
            22500: ["luminous plus", "lmn plus", "lum plus", "luminous+", "lmn+", "lum+"],
            23000: ["verse", "vrs"],
            24000: ["x-verse", "x-vrs", "x verse", "x vrs", "x-v", "xv"],
            24500: ["x-verse-x", "x-vrs-x", "x verse x", "x vrs x", "xvrsx", "xversex", "xvx", "x-v-x"]
        }

    @staticmethod
    def _parse_random_range(value):
        """返回定数闭区间，整数和 + 标级沿用插件的分档规则。"""
        if re.fullmatch(r"(?:[1-9]|1[0-6])\+?", value):
            base = Decimal(value.rstrip("+"))
            if value.endswith("+"):
                return base + Decimal("0.5"), base + Decimal("0.9")
            return base, base + Decimal("0.4")
        if re.fullmatch(r"(?:[1-9]|1[0-6])\.[0-9]", value):
            number = Decimal(value)
            if number <= 16:
                return number, number
        raise ValueError("难度请输入 1–16 的整数或整数加 +；定数请输入 1.0–16.0 的一位小数。")

    def get_random_chart(self, arguments):
        """按谱面等概率抽取，返回 (歌曲, 谱面)，无匹配时返回 None。"""
        if len(arguments) not in (1, 2):
            raise ValueError("用法：/random 难度或定数 [另一个难度或定数]，例如 /random 14+ 或 /random 13.5 14+。")
        ranges = [self._parse_random_range(value) for value in arguments]
        lower = min(item[0] for item in ranges)
        upper = max(item[1] for item in ranges)
        candidates = []
        seen = set()
        for song in self.playable_song_map.values():
            for chart in song.get("difficulties", []):
                index = chart.get("difficulty")
                # WORLD'S END 使用星级，不属于普通难度/定数体系。
                if index not in range(len(self.DIFFICULTY_NAMES)):
                    continue
                try:
                    constant = Decimal(str(chart.get("level_value")))
                except InvalidOperation:
                    continue
                key = (song.get("id"), index)
                if constant.is_finite() and lower <= constant <= upper and key not in seen:
                    candidates.append((song, chart))
                    seen.add(key)
        return random.choice(candidates) if candidates else None

    def generate_level_map(self):
        const = 1.0
        while const <= 16.9:
            self.level_map[f"{const:.1f}"] = (const - 1e-6, const + 1e-6)
            const += 0.1
        for level in range(1, 17):
            self.level_map[str(level)] = (level - 1e-6, level + 0.4 + 1e-6)
            self.level_map[str(level) + '+'] = (level + 0.5 - 1e-6, level + 0.9 + 1e-6)

    def _normalize_qq(self, qq_number) -> str:
        """统一QQ号格式，避免空白字符导致查不到同一用户。"""
        return str(qq_number).strip()

    @staticmethod
    def _query_error(code: str, message: str):
        """Return a structured query failure without changing successful result shapes."""
        return {"_error": {"code": code, "message": message}}

    @staticmethod
    def _is_query_error(result) -> bool:
        return isinstance(result, dict) and isinstance(result.get("_error"), dict)
    
    def encode(self, qq: str) -> str:
        """QQ号转短码，如 1209118572 -> 某个字母数字串"""
        qq = int(qq)

        if qq == 0:
            return "0"
        
        chars = "0123456789abcdefghijklmnopqrstuvwxyz"
        result = []
        num = qq
        
        while num > 0:
            result.append(chars[num % 36])
            num //= 36
        
        return ''.join(reversed(result))
    
    def decode(self, code: str) -> str:
        """短码转QQ号"""
        chars = "0123456789abcdefghijklmnopqrstuvwxyz"
        result = 0
        for char in code:
            result = result * 36 + chars.index(char)
        return str(result)

    def load_config(self):
        """获取开发者API密钥与OAuth应用信息"""
        if self.config_file.exists():
            try:
                with open(self.config_file, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                    self.developer_api_key = data.get("developer_api_key")
                    self.oauth_app = data.get('oauth_app')
            except Exception as e:
                logger.error(f"读取API密钥与OAuth应用信息失败: {e}")

    def init_db(self):
        """初始化SQLite数据库"""
        try:
            with sqlite3.connect(self.db_file) as conn:
                conn.execute('''
                    CREATE TABLE IF NOT EXISTS tokens (
                        qq_number TEXT PRIMARY KEY,
                        token_data TEXT NOT NULL,
                        updated_at INTEGER
                    )
                ''')
                conn.execute('''
                    CREATE TABLE IF NOT EXISTS friend_codes (
                        qq_number TEXT PRIMARY KEY,
                        friend_code TEXT NOT NULL,
                        updated_at INTEGER
                    )
                ''')
                conn.commit()
            logger.info(f"数据库初始化成功: {self.db_file}")
        except Exception as e:
            logger.error(f"数据库初始化失败: {e}")

    def get_token(self, qq_number: str):
        """从数据库获取token"""
        qq_number = self._normalize_qq(qq_number)
        try:
            with sqlite3.connect(self.db_file) as conn:
                cursor = conn.execute(
                    'SELECT token_data FROM tokens WHERE qq_number = ?',
                    (qq_number,)
                )
                row = cursor.fetchone()
                if row:
                    return json.loads(row[0])

                # 读不到时输出少量样本，帮助定位“写入键和查询键不一致”问题
                sample_rows = conn.execute(
                    'SELECT qq_number FROM tokens ORDER BY updated_at DESC LIMIT 5'
                ).fetchall()
                sample_keys = [item[0] for item in sample_rows]
                logger.warning(
                    f"用户 {qq_number} 在DB中无token记录，DB路径: {self.db_file}，现有样本QQ: {sample_keys}"
                )
            return None
        except Exception as e:
            logger.error(f"读取token失败 ({qq_number}): {e}")
            return None

    def save_token(self, qq_number: str, token_data: dict):
        """保存token到数据库"""
        qq_number = self._normalize_qq(qq_number)
        try:
            with self.db_lock:
                with sqlite3.connect(self.db_file) as conn:
                    payload = json.dumps(token_data, ensure_ascii=False)
                    conn.execute(
                        'INSERT OR REPLACE INTO tokens (qq_number, token_data, updated_at) VALUES (?, ?, ?)',
                        (qq_number, payload, int(time.time()))
                    )
                    conn.commit()

                    verify = conn.execute(
                        'SELECT LENGTH(token_data), updated_at FROM tokens WHERE qq_number = ?',
                        (qq_number,)
                    ).fetchone()

            if not verify:
                logger.error(f"Token写入后回读失败 ({qq_number}) -> {self.db_file}")
                return False

            logger.info(
                f"Token已保存并验证 ({qq_number}) -> {self.db_file}, token_len={verify[0]}, updated_at={verify[1]}"
            )
            return True
        except Exception as e:
            logger.error(f"保存token失败 ({qq_number}): {e}")
            return False

    def get_friend_code_from_db(self, qq_number: str):
        """从数据库获取好友码"""
        qq_number = self._normalize_qq(qq_number)
        try:
            with sqlite3.connect(self.db_file) as conn:
                cursor = conn.execute(
                    'SELECT friend_code FROM friend_codes WHERE qq_number = ?',
                    (qq_number,)
                )
                row = cursor.fetchone()
                if row:
                    return row[0]
            return None
        except Exception as e:
            logger.error(f"读取好友码失败 ({qq_number}): {e}")
            return None

    def save_friend_code(self, qq_number: str, friend_code: str):
        """保存好友码到数据库"""
        qq_number = self._normalize_qq(qq_number)
        try:
            with self.db_lock:
                with sqlite3.connect(self.db_file) as conn:
                    conn.execute(
                        'INSERT OR REPLACE INTO friend_codes VALUES (?, ?, ?)',
                        (qq_number, friend_code, int(time.time()))
                    )
                    conn.commit()
            logger.info(f"好友码已保存 ({qq_number}): {friend_code}")
        except Exception as e:
            logger.error(f"保存好友码失败 ({qq_number}): {e}")

    async def handle_oauth(self, qq_number, code):
        qq_number = self._normalize_qq(qq_number)
        async with self._user_token_lock(qq_number):
            return await self._handle_oauth_locked(qq_number, code)

    async def _handle_oauth_locked(self, qq_number, code):
        """
        处理 OAuth 授权回调
        
        Args:
            qq_number: 用户的QQ号
            code: 授权码      
        """
        qq_number = self._normalize_qq(qq_number)

        try:
            # 1. 用 code 换取 token（异步HTTP请求）
            token_data = await self._exchange_code(code)
            
            # 2. 验证token数据
            if not token_data or 'access_token' not in token_data:
                logger.error(f"用户 {qq_number} 授权失败：换取到的token数据无效")
                return False
            
            # 3. 计算过期时间
            current_time = int(time.time())
            token_data['expires_at'] = current_time + token_data.get('expires_in', 900) # 默认过期时间是15min
            token_data['updated_at'] = current_time
            
            # 4. 保存到数据库
            saved = self.save_token(qq_number, token_data)
            if not saved:
                logger.error(f"用户 {qq_number} 授权失败：token写入数据库失败")
                return False
            
            # 5. 记录成功日志
            logger.info(f"✅ 用户 {qq_number} 授权成功！")
            logger.info(f"   token_db_path: {self.db_file}")
            return True
            
        except asyncio.TimeoutError:
            logger.error("请求超时，服务器可能暂时无法访问")
            return False
        except aiohttp.ClientConnectorError:
            logger.error("网络连接失败，请检查服务器网络")
            return False
        except aiohttp.ClientResponseError as e:
            logger.error(f"服务器返回错误: {e.status}")
            return False
        except json.JSONDecodeError:
            logger.error("服务器返回数据格式错误")
            return False
        except Exception as e:
            logger.error(f"未知错误: {str(e)}")
            return False

    async def close(self):
        tasks = tuple(self._jacket_tasks.values())
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._jacket_tasks.clear()
        if self._jacket_session is not None and not self._jacket_session.closed:
            await self._jacket_session.close()
        await self._http.close()

    @staticmethod
    def _valid_token_response(data):
        return (
            isinstance(data, dict)
            and isinstance(data.get('access_token'), str) and bool(data['access_token'])
            and isinstance(data.get('refresh_token'), str) and bool(data['refresh_token'])
            and str(data.get('token_type', '')).lower() == 'bearer'
            and type(data.get('expires_in')) is int and data['expires_in'] > 0
        )

    async def _request_token(self, data, *, isolated=False):
        # OAuth 成功和错误响应都在顶层；POST 不自动重试，避免重用已轮换的令牌。
        status, result = await self._http.request_json(
            'POST', 'https://maimai.lxns.net/api/v0/oauth/token',
            data=data, total_time=30, isolated=isolated,
        )
        if status != 200:
            error = result.get('error', 'oauth_error') if isinstance(result, dict) else 'oauth_error'
            raise aiohttp.ClientResponseError(None, (), status=status, message=str(error))
        if not self._valid_token_response(result):
            raise ValueError('落雪 OAuth 令牌响应格式异常')
        return dict(result, token_type='Bearer')

    async def _exchange_code(self, code: str):
        return await self._request_token({
            'grant_type': 'authorization_code',
            'code': code,
            'client_id': self.oauth_app.get('client_id'),
            'client_secret': self.oauth_app.get('client_secret'),
            'redirect_uri': self.oauth_app.get('redirect_uri'),
        }, isolated=True)

    @asynccontextmanager
    async def _user_token_lock(self, qq_number):
        # 回调和查询运行在不同线程/事件循环；异步等待线程锁，取消时不遗留锁。
        lock = self._token_refresh_locks.setdefault(qq_number, Lock())
        while not lock.acquire(blocking=False):
            await asyncio.sleep(0.05)
        try:
            yield
        finally:
            lock.release()

    async def get_access_token(self, qq_number: str):
        qq_number = self._normalize_qq(qq_number)
        async with self._user_token_lock(qq_number):
            return await self._get_access_token_locked(qq_number)

    async def _get_access_token_locked(self, qq_number: str):
        qq_number = self._normalize_qq(qq_number)
        logger.info(f"获取用户 {qq_number} 的access token")
        
        # 从数据库读取token
        token_data = self.get_token(qq_number)
        if token_data is None:
            logger.warning(f"用户 {qq_number} 未授权")
            return self._query_error(
                "auth_required",
                "你还未完成落雪 OAuth 授权，请私聊 Bot 发送 /bind，并点击授权链接完成授权。"
            )

        try:
            expires_at = float(token_data.get('expires_at', 0))
        except (TypeError, ValueError):
            expires_at = 0
        if token_data.get('access_token') and math.isfinite(expires_at) and expires_at > time.time() + 60:
            return token_data

        try:
            # 1. 刷新token；等待锁的查询会重新读取数据库中的新令牌。
            refresh_token = token_data.get('refresh_token')
            if not refresh_token:
                return self._query_error(
                    "auth_expired",
                    "你的落雪授权信息不完整，请私聊 Bot 重新发送 /bind，并点击新的授权链接完成授权。"
                )
            new_token_data = await self._refresh_access_token(refresh_token)
            
            # 2. 验证token数据
            if not self._valid_token_response(new_token_data):
                return self._query_error(
                    "auth_refresh_failed",
                    "暂时无法刷新落雪授权，请稍后重试；如果持续失败，请重新发送 /bind 授权。"
                )
            
            # 3. 计算过期时间
            current_time = int(time.time())
            new_token_data['expires_at'] = current_time + new_token_data.get('expires_in', 900) # 默认过期时间是15min
            new_token_data['updated_at'] = current_time
            
            # 4. 保存到数据库
            if not self.save_token(qq_number, new_token_data):
                return self._query_error("auth_save_failed", "落雪授权保存失败，请联系管理员检查数据库。")
            
            # 5. 记录成功日志
            logger.info(f"✅ 用户 {qq_number} 刷新token成功！")

            return new_token_data
            
        except asyncio.TimeoutError:
            logger.error("请求超时，服务器可能暂时无法访问")
            return self._query_error("auth_refresh_failed", "刷新落雪授权超时，请稍后重试。")
        except aiohttp.ClientConnectorError:
            logger.error("网络连接失败，请检查服务器网络")
            return self._query_error("auth_refresh_failed", "暂时无法连接落雪服务，请稍后重试。")
        except aiohttp.ClientResponseError as e:
            error_detail = str(e.message or e).lower()
            if "invalid_grant" in error_detail:
                logger.warning(f"用户 {qq_number} 的 refresh token 已失效")
                return self._query_error(
                    "auth_expired",
                    "你的落雪授权已失效或已超过有效期，请私聊 Bot 重新发送 /bind，并点击新的授权链接完成授权。"
                )
            logger.error(f"服务器返回错误: {e.status}, {e.message}")
            return self._query_error("auth_refresh_failed", "落雪授权刷新失败，请稍后重试。")
        except json.JSONDecodeError:
            logger.error("服务器返回数据格式错误")
            return self._query_error("auth_refresh_failed", "落雪授权响应异常，请稍后重试。")
        except Exception as e:
            logger.error(f"未知错误: {str(e)}")
            return self._query_error("auth_refresh_failed", "落雪授权刷新失败，请稍后重试。")
        
    async def _refresh_access_token(self, refresh_token: str):
        logger.info("获取刷新令牌……")
        return await self._request_token({
            'grant_type': 'refresh_token',
            'client_id': self.oauth_app.get('client_id'),
            'client_secret': self.oauth_app.get('client_secret'),
            'refresh_token': refresh_token,
        })

    @staticmethod
    def _catalog_indexes(songs, versions):
        if not isinstance(songs, list) or not songs or not isinstance(versions, list):
            raise ValueError("曲库格式异常")
        complete, playable = {}, {}
        dated = any('release_date' in song for song in songs)
        for song in songs:
            sid = song['id']
            charts = song['difficulties']
            if (type(sid) is not int or sid in complete or not isinstance(song.get('title'), str)
                    or not isinstance(charts, list) or not charts):
                raise ValueError("曲目格式异常")
            complete[sid] = song
            if sid >= 8000 or song.get('disabled') or charts[0]['difficulty'] == 5:
                continue
            # 老缓存整库没有日期字段，仍允许查询。
            if dated and not (song.get('release_date') or '').strip():
                continue
            for index, chart in enumerate(charts):
                value = chart['level_value']
                if (chart['difficulty'] != index or type(value) not in (int, float)
                        or not math.isfinite(value)):
                    raise ValueError("谱面格式异常")
            playable[sid] = song
        names = {0: 'UNKNOWN', **{v['version']: v.get('title', '未知') for v in versions}}
        return complete, playable, names

    async def load_data(self, force_refresh=False):
        if not force_refresh and self.songs_file.exists():
            try:
                with self.songs_file.open(encoding='utf-8') as f:
                    data = json.load(f)
                songs = data['songs']
                indexes = self._catalog_indexes(songs, data.get('versions', []))
                self.song_map, self.playable_song_map, self.version_map = indexes
                self.songs = songs
                return songs
            except Exception as exc:
                logger.error(f"读取本地曲库失败: {type(exc).__name__}")
        await self.fetch_from_api()
        return self.songs

    def _save_catalog(self, songs, versions):
        f = NamedTemporaryFile(mode='w', encoding='utf-8', dir=self.songs_file.parent, delete=False)
        temp = Path(f.name)
        try:
            with f:
                json.dump({'songs': songs, 'versions': versions}, f, ensure_ascii=False, indent=2)
            temp.replace(self.songs_file)
        finally:
            temp.unlink(missing_ok=True)

    async def fetch_from_api(self):
        async with self._refresh_lock:
            return await self._refresh_catalog()

    async def _refresh_catalog(self):
        logger.info("正在从API加载曲目数据...")
        try:
            status, data = await self._http.request_json(
                'GET', 'https://maimai.lxns.net/api/v0/chunithm/song/list',
                # 全量曲库包含历史删除曲及未上线曲，不能同时传 version。
                params={'notes': 'true', 'all': 'true'}, total_time=30,
            )
            if status != 200 or not isinstance(data, dict) or not isinstance(data.get('songs'), list):
                raise ValueError(f'歌曲API返回错误: HTTP {status}')
            songs = data['songs']
            versions = data.get('versions', [])
            indexes = self._catalog_indexes(songs, versions)
            result = 'ok'
            try:
                status, aliases = await self._http.request_json(
                    'GET', 'https://maimai.lxns.net/api/v0/chunithm/alias/list', total_time=30,
                )
                if status != 200 or not isinstance(aliases, dict) or not isinstance(aliases.get('aliases'), list):
                    raise ValueError(f'别名API返回错误: HTTP {status}')
                alias_map = {item['song_id']: item['aliases'] for item in aliases['aliases']}
                if not alias_map or any(type(k) is not int or not isinstance(v, list)
                                        or not all(isinstance(a, str) for a in v)
                                        for k, v in alias_map.items()):
                    raise ValueError("别名数据异常")
            except (aiohttp.ClientError, OSError, ValueError, KeyError, TypeError) as exc:
                result = 'songs_only'
                alias_map = {sid: song.get('aliases', []) for sid, song in self.song_map.items()}
                logger.warning(f'别名加载失败，保留已有别名: {type(exc).__name__}')
            for song in songs:
                song['aliases'] = alias_map.get(song['id'], [])
            self._save_catalog(songs, versions)
            self.songs = songs
            self.song_map, self.playable_song_map, self.version_map = indexes
            logger.info(f'从API加载了 {len(songs)} 首歌曲')
            return result
        except Exception as exc:
            logger.error(f'加载曲目数据失败，保留已有数据: {type(exc).__name__}')
            return 'failed'

    def cleanup_old_files(self, max_age_hours=1):
        """
        清理过期的临时文件
        
        Args:
            max_age_hours: 文件最大保留时间（小时）
        """
        current_time = time.time()
        for file_path in self.temp_dir.glob("*"):
            if file_path.is_file():
                file_age = current_time - file_path.stat().st_mtime
                if file_age > max_age_hours * 3600:
                    file_path.unlink()

    async def get_jacket(self, song_id: int) -> Path:
        """
        获取曲绘文件路径
        
        Args:
            song_id: 歌曲ID
        
        Returns:
            Path: 曲绘文件的本地路径
        """
        jacket_path = self.jackets_dir / f"{song_id}.png"
        if jacket_path.is_file():
            logger.debug(f"从本地加载曲绘: {song_id}")
            return jacket_path

        loop = asyncio.get_running_loop()
        if self._jacket_session_loop is not None and self._jacket_session_loop is not loop:
            raise RuntimeError("曲绘 HTTP 会话不能跨事件循环使用")
        if self._jacket_session is None or self._jacket_session.closed:
            self._jacket_session_loop = loop
            self._jacket_session = aiohttp.ClientSession(
                connector=aiohttp.TCPConnector(limit=12, limit_per_host=6, ttl_dns_cache=300),
                cookie_jar=aiohttp.DummyCookieJar(),
            )
            self._jacket_semaphore = asyncio.Semaphore(6)

        task = self._jacket_tasks.get(song_id)
        if task is None:
            task = asyncio.create_task(self._download_jacket(song_id, jacket_path))
            self._jacket_tasks[song_id] = task
        try:
            return await task
        finally:
            if task.done() and self._jacket_tasks.get(song_id) is task:
                self._jacket_tasks.pop(song_id, None)

    async def _download_jacket(self, song_id, jacket_path):
        url = f"https://assets2.lxns.net/chunithm/jacket/{song_id}.png"
        try:
            async with self._jacket_semaphore:
                async with self._jacket_session.get(
                    url, timeout=aiohttp.ClientTimeout(total=10), allow_redirects=False
                ) as response:
                    if response.status != 200:
                        logger.warning(f"曲绘下载失败 {song_id}: HTTP {response.status}")
                        return None
                    payload = await response.read()
            if not payload.startswith(b"\x89PNG\r\n\x1a\n"):
                logger.warning(f"曲绘响应格式异常: {song_id}")
                return None
            temp_path = jacket_path.with_name(f".{jacket_path.name}.{id(asyncio.current_task())}.tmp")
            try:
                await asyncio.to_thread(temp_path.write_bytes, payload)
                await asyncio.to_thread(temp_path.replace, jacket_path)
            finally:
                if temp_path.exists():
                    temp_path.unlink(missing_ok=True)
            logger.debug(f"曲绘下载成功: {song_id}")
            return jacket_path
        except asyncio.CancelledError:
            raise
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
            logger.warning(f"曲绘下载异常 {song_id}: {type(exc).__name__}")
            return None

    async def prefetch_jackets(self, song_ids):
        """有限并发预取曲绘，去重后复用同一下载任务。"""
        ids = tuple(dict.fromkeys(i for i in song_ids if isinstance(i, int)))
        if ids:
            await asyncio.gather(*(self.get_jacket(i) for i in ids), return_exceptions=True)
        
    async def get_from_developer_api(self, url, total_time=10, headers=None, return_error=False):
        if not headers:
            headers = {'Authorization': self.developer_api_key}

        def fail(code, message):
            return self._query_error(code, message) if return_error else None

        try:
            status, data = await self._http.request_json(
                'GET', url, total_time=total_time, headers=headers,
            )
            if status == 401:
                if headers.get('Authorization', '').lower().startswith('bearer '):
                    return fail('auth_expired', '你的落雪授权已失效，请私聊 Bot 重新发送 /bind，并点击新的授权链接完成授权。')
                return fail('api_unauthorized', '查询接口未授权，请联系管理员检查 API 配置。')
            if status == 403:
                return fail('api_forbidden', '落雪接口拒绝访问，请检查账号的第三方访问设置及应用授权权限。')
            if status == 404:
                return fail('account_not_found', '没有查询到对应的账号数据，请确认账号绑定和同步状态。')
            if status == 429:
                return fail('api_rate_limited', '落雪接口请求过于频繁，请稍后重试。')
            if status != 200:
                return fail('api_error', f'落雪接口返回异常（HTTP {status}），请稍后重试。')
            if not isinstance(data, dict):
                return fail('api_response_invalid', '落雪接口返回了无法解析的数据，请稍后重试。')
            if data.get('success') is True and 'data' in data:
                return data['data']
            error = data.get('message') or '响应缺少有效的 success/data 字段'
            logger.warning(f'落雪 API 返回失败: {url}, {error}')
            return fail('api_error', f'落雪接口返回错误：{error}')
        except asyncio.TimeoutError:
            return fail('api_timeout', '访问落雪接口超时，请稍后重试。')
        except (aiohttp.ClientError, OSError) as exc:
            logger.warning(f'落雪网络请求失败: {url}, {type(exc).__name__}')
            return fail('api_unavailable', '暂时无法连接落雪服务，请稍后重试。')
        except (ValueError, UnicodeError):
            logger.warning(f'落雪响应格式异常: {url}')
            return fail('api_response_invalid', '落雪接口返回了无法解析的数据，请稍后重试。')
        except Exception:
            logger.exception(f'落雪查询发生未预期错误: {url}')
            return fail('api_error', '查询落雪数据时发生异常，请稍后重试。')

    async def get_friend_code(self, qq_number, total_time=10):
        qq_number = str(qq_number)
        # 从数据库查询好友码
        cached_friend_code = self.get_friend_code_from_db(qq_number)
        if cached_friend_code:
            logger.info(f"成功在本地查询到{qq_number}的好友码")
            return cached_friend_code
        else:
            logger.info(f"没有在本地查询到{qq_number}的好友码，正在向落雪查询好友码...")
            return await self.bind_by_qq(qq_number, total_time=total_time)

    async def bind_by_qq(self, qq_number, total_time=10):
        qq_number = str(qq_number)
        url = f"https://maimai.lxns.net/api/v0/chunithm/player/qq/{qq_number}"
        data = await self.get_from_developer_api(url=url, total_time=total_time)

        if data != None and data.get('friend_code'):
            cached_code = self.get_friend_code_from_db(qq_number)
            if data['friend_code'] == cached_code:
                logger.info(f"QQ号{qq_number}已与落雪账号绑定，不需重复绑定")
                return data['friend_code']
            else:
                logger.info(f"QQ号{qq_number}绑定落雪账号成功！")
                self.save_friend_code(qq_number, data['friend_code'])
                return data['friend_code']
        else:
            # 尝试用个人token查询好友码
            token_data = await self.get_access_token(qq_number)

            if self._is_query_error(token_data):
                logger.error("无法获取访问令牌，无法查询overpower！")
                return None

            if token_data is None:
                logger.error("无法获取访问令牌，无法查询overpower！")
                return None

            url = "https://maimai.lxns.net/api/v0/user/chunithm/player"
            headers = {
                "Authorization": token_data.get("token_type","") + " " + token_data.get("access_token","")
            }
            data = await self.get_from_developer_api(url=url, total_time=total_time, headers=headers)
            if data is None:
                logger.error("查询玩家信息失败，无法获取好友码！")
                return None
            
            friend_code = data.get('friend_code')
            if friend_code:
                self.save_friend_code(qq_number, friend_code)
            return friend_code

        
    async def get_player(self, friend_code, total_time=10, return_error=False):
        url = f"https://maimai.lxns.net/api/v0/chunithm/player/{friend_code}"
        data = await self.get_from_developer_api(url=url, total_time=total_time, return_error=return_error)

        if data is None or self._is_query_error(data):
            logger.error("查询玩家信息失败！")
        else:
            logger.info("查询玩家信息成功！")

        return data

    def valid_scores(self, scores, *, require_rating=False):
        skipped = 0
        for score in scores:
            if not isinstance(score, dict):
                skipped += 1
                continue
            sid, index = score.get('id'), score.get('level_index')
            song = self.playable_song_map.get(sid) if type(sid) is int else None
            points = score.get('score')
            rating = score.get('rating', None if require_rating else 0)
            if (not song or type(index) is not int or not 0 <= index < len(song['difficulties'])
                    or type(points) is not int or not 0 <= points <= 1010000
                    or type(rating) not in (float, int) or not 0 <= rating < 100):
                skipped += 1
                continue
            combo = score.get('full_combo')
            if not isinstance(combo, str) or combo not in self.fullcombo_rank:
                combo = None
            yield dict(score, full_combo=combo, song_name=song['title'],
                       level_value=song['difficulties'][index]['level_value'])
        if skipped:
            logger.debug(f"已跳过 {skipped} 条不可用或异常成绩")

    async def get_b30(self, friend_code, total_time=10):
        url = f"https://maimai.lxns.net/api/v0/chunithm/player/{friend_code}/bests"
        data = await self.get_from_developer_api(url=url, total_time=total_time, return_error=True)

        if self._is_query_error(data):
            logger.error("查询b30失败！")
            return data
        if data is None:
            logger.error("查询b30失败：接口未返回数据")
            return self._query_error("api_error", "暂时无法获取 B30 成绩，请稍后重试。")
        if not isinstance(data, dict) or any(
            not isinstance(data.get(key, []), list)
            for key in ('bests', 'new_bests')
        ):
            logger.error("查询b30失败：成绩响应格式异常")
            return self._query_error("api_response_invalid", "落雪返回的 B30 成绩格式异常，请稍后重试。")
        logger.info("查询b30成功！")

        for key in ('bests', 'new_bests', 'selections'):
            rows = data.get(key)
            data[key] = list(self.valid_scores(rows, require_rating=True)) if isinstance(rows, list) else []
        return data
        
    async def get_overpower_level(self, qq_number: str, total_time=10):
        token_data = await self.get_access_token(qq_number)

        if self._is_query_error(token_data):
            return token_data
        if token_data is None:
            logger.error("无法获取访问令牌，无法查询overpower！")
            return self._query_error("auth_required", "无法获取落雪授权，请私聊 Bot 发送 /bind 并完成授权。")

        url = "https://maimai.lxns.net/api/v0/user/chunithm/player/scores"
        headers = {
            "Authorization": token_data.get("token_type","") + " " + token_data.get("access_token","")
        }
        data = await self.get_from_developer_api(url=url, total_time=total_time, headers=headers, return_error=True)

        if self._is_query_error(data):
            logger.error("查询overpower失败！")
            return data
        if not isinstance(data, list):
            return self._query_error("api_error", "查询 OVERPOWER 失败，请稍后重试。")
        
        #score = data[0]
        #logger.info(f"overpwer: {score.get('over_power', 0)}")
        
        level_list = []
        total_op = {}
        user_op = {}
        all_cnt = {}
        ajc_cnt = {}
        aj_cnt = {}
        fc_cnt = {}
        sssp_cnt = {}
        sss_cnt = {}

        for song in self.playable_song_map.values():
            # 紫谱
            if len(song.get("difficulties", [{}])) == 4:
                level = song.get("difficulties", [{}])[3].get("level", '0')
                const = song.get("difficulties", [{}])[3].get("level_value", 0)
                if level not in level_list:
                    level_list.append(level)
                    total_op[level] = 0
                    user_op[level] = 0
                    all_cnt[level] = 0
                    ajc_cnt[level] = 0
                    aj_cnt[level] = 0
                    fc_cnt[level] = 0
                    sssp_cnt[level] = 0
                    sss_cnt[level] = 0
                total_op[level] += (const + 3) * 5 # 单曲理论值OP = (定数 + 3) * 5
                all_cnt[level] += 1

            # 黑谱
            if len(song.get("difficulties", [{}])) == 5:
                level = song.get("difficulties", [{}])[4].get("level", '0')
                const = song.get("difficulties", [{}])[4].get("level_value", 0)
                if level not in level_list:
                    level_list.append(level)
                    total_op[level] = 0
                    user_op[level] = 0
                    all_cnt[level] = 0
                    ajc_cnt[level] = 0
                    aj_cnt[level] = 0
                    fc_cnt[level] = 0
                    sssp_cnt[level] = 0
                    sss_cnt[level] = 0
                total_op[level] += (const + 3) * 5 # 单曲理论值OP = (定数 + 3) * 5
                all_cnt[level] += 1

        op_list = {} # 防止有重复的成绩，dict的格式为：(song_id, level_index): (overpower, full_combo, rank)
        
        for score in self.valid_scores(data):
            song_id = score['id']
            level_index = score.get('level_index')
            overpower = self._score_op(score)
            full_combo = score.get('full_combo')
            rank = score.get('rank')
            if (level_index != 3 and level_index != 4) or song_id is None or overpower is None:
                continue
            # 必须要是最高难度
            if level_index != len(self.song_map[song_id].get("difficulties", [])) - 1:
                continue
            
            if (song_id, level_index) not in op_list:
                op_list[(song_id, level_index)] = (overpower, full_combo, rank)
            # 如果有重复成绩，保留更好的成绩
            elif op_list[(song_id, level_index)][0] < overpower:
                op_list[(song_id, level_index)] = (overpower, full_combo, rank)

        for key, value in op_list.items(): # value 为 (overpower, full_combo, rank)
            song_id, level_index = key
            overpower, full_combo, rank = value
            level = self.song_map[song_id]['difficulties'][level_index].get('level', '0')

            user_op[level] += overpower

            if full_combo == "alljusticecritical":
                ajc_cnt[level] += 1
                aj_cnt[level] += 1
                fc_cnt[level] += 1
            elif full_combo == "alljustice":
                aj_cnt[level] += 1
                fc_cnt[level] += 1
            elif full_combo == "fullcombo":
                fc_cnt[level] += 1

            if rank == "sssp":
                sssp_cnt[level] += 1
                sss_cnt[level] += 1
            elif rank == "sss":
                sss_cnt[level] += 1

        result = {
            "ALL": {
                "all": 0,
                "ajc": 0,
                "aj": 0,
                "fc": 0,
                "sssp": 0,
                "sss": 0,
                "user_op": 0,
                "total_op": 0
            }
        }
        level_list.sort(reverse=True)
        
        for level in level_list:
            user_op[level] = math.floor(user_op[level] * 100 + 1e-7) / 100
            result[level] = {
                "all": all_cnt[level],
                "ajc": ajc_cnt[level],
                "aj": aj_cnt[level],
                "fc": fc_cnt[level],
                "sssp": sssp_cnt[level],
                "sss": sss_cnt[level],
                "user_op": user_op[level],
                "total_op": total_op[level]
            }
            result["ALL"]['all'] += all_cnt[level]
            result["ALL"]['ajc'] += ajc_cnt[level]
            result["ALL"]['aj'] += aj_cnt[level]
            result["ALL"]['fc'] += fc_cnt[level]
            result["ALL"]['sssp'] += sssp_cnt[level]
            result["ALL"]['sss'] += sss_cnt[level]
            result["ALL"]['user_op'] += user_op[level]
            result["ALL"]['total_op'] += total_op[level]

        logger.info("计算OVERPOWER完成")

        return result
    
    async def get_overpower_version(self, qq_number: str, total_time=10):
        token_data = await self.get_access_token(qq_number)
        
        if self._is_query_error(token_data):
            return token_data
        if token_data is None:
            logger.error("无法获取访问令牌，无法查询overpower！")
            return self._query_error("auth_required", "无法获取落雪授权，请私聊 Bot 发送 /bind 并完成授权。")

        url = "https://maimai.lxns.net/api/v0/user/chunithm/player/scores"
        headers = {
            "Authorization": token_data.get("token_type","") + " " + token_data.get("access_token","")
        }
        data = await self.get_from_developer_api(url=url, total_time=total_time, headers=headers, return_error=True)

        if self._is_query_error(data):
            logger.error("查询overpower失败！")
            return data
        if not isinstance(data, list):
            return self._query_error("api_error", "查询 OVERPOWER 失败，请稍后重试。")
        
        version_list = []
        total_op = {}
        user_op = {}
        all_cnt = {}
        ajc_cnt = {}
        aj_cnt = {}
        fc_cnt = {}
        sssp_cnt = {}
        sss_cnt = {}

        for song in self.playable_song_map.values():
            # 紫谱
            if len(song.get("difficulties", [{}])) == 4:
                version = song.get("difficulties", [{}])[3].get("version", 0)
                const = song.get("difficulties", [{}])[3].get("level_value", 0)
                if version not in version_list:
                    version_list.append(version)
                    total_op[version] = 0
                    user_op[version] = 0
                    all_cnt[version] = 0
                    ajc_cnt[version] = 0
                    aj_cnt[version] = 0
                    fc_cnt[version] = 0
                    sssp_cnt[version] = 0
                    sss_cnt[version] = 0
                total_op[version] += (const + 3) * 5 # 单曲理论值OP = (定数 + 3) * 5
                all_cnt[version] += 1

            # 黑谱
            if len(song.get("difficulties", [{}])) == 5:
                version = song.get("difficulties", [{}])[4].get("version", 0)
                const = song.get("difficulties", [{}])[4].get("level_value", 0)
                if version not in version_list:
                    version_list.append(version)
                    total_op[version] = 0
                    user_op[version] = 0
                    all_cnt[version] = 0
                    ajc_cnt[version] = 0
                    aj_cnt[version] = 0
                    fc_cnt[version] = 0
                    sssp_cnt[version] = 0
                    sss_cnt[version] = 0
                total_op[version] += (const + 3) * 5 # 单曲理论值OP = (定数 + 3) * 5
                all_cnt[version] += 1

        op_list = {} # 防止有重复的成绩，dict的格式为：song_id: (overpower, full_combo, rank)
        
        for score in self.valid_scores(data):
            song_id = score['id']
            level_index = score.get('level_index')
            overpower = self._score_op(score)
            full_combo = score.get('full_combo')
            rank = score.get('rank')
            if (level_index != 3 and level_index != 4) or song_id is None or overpower is None:
                continue
            # 必须要是最高难度
            if level_index != len(self.song_map[song_id].get("difficulties", [])) - 1:
                continue

            if song_id not in op_list:
                op_list[song_id] = (overpower, full_combo, rank)
            # 如果有重复成绩，保留更好的成绩
            elif op_list[song_id][0] < overpower:
                op_list[song_id] = (overpower, full_combo, rank)

        for key, value in op_list.items(): # value 为 (overpower, full_combo, rank)
            song_id = key
            overpower, full_combo, rank = value
            version = self.song_map[song_id]['difficulties'][-1].get('version', 0)

            user_op[version] += overpower

            if full_combo == "alljusticecritical":
                ajc_cnt[version] += 1
                aj_cnt[version] += 1
                fc_cnt[version] += 1
            elif full_combo == "alljustice":
                aj_cnt[version] += 1
                fc_cnt[version] += 1
            elif full_combo == "fullcombo":
                fc_cnt[version] += 1

            if rank == "sssp":
                sssp_cnt[version] += 1
                sss_cnt[version] += 1
            elif rank == "sss":
                sss_cnt[version] += 1

        result = {
            "ALL": {
                "all": 0,
                "ajc": 0,
                "aj": 0,
                "fc": 0,
                "sssp": 0,
                "sss": 0,
                "user_op": 0,
                "total_op": 0
            }
        }
        version_list.sort()
        
        for version in version_list:
            user_op[version] = math.floor(user_op[version] * 100 + 1e-7) / 100
            result[version] = {
                "all": all_cnt[version],
                "ajc": ajc_cnt[version],
                "aj": aj_cnt[version],
                "fc": fc_cnt[version],
                "sssp": sssp_cnt[version],
                "sss": sss_cnt[version],
                "user_op": user_op[version],
                "total_op": total_op[version]
            }
            result["ALL"]['all'] += all_cnt[version]
            result["ALL"]['ajc'] += ajc_cnt[version]
            result["ALL"]['aj'] += aj_cnt[version]
            result["ALL"]['fc'] += fc_cnt[version]
            result["ALL"]['sssp'] += sssp_cnt[version]
            result["ALL"]['sss'] += sss_cnt[version]
            result["ALL"]['user_op'] += user_op[version]
            result["ALL"]['total_op'] += total_op[version]

        logger.info("计算OVERPOWER完成")

        return result
    
    async def get_overpower_genre(self, qq_number: str, total_time=10):
        token_data = await self.get_access_token(qq_number)

        if self._is_query_error(token_data):
            return token_data
        if token_data is None:
            logger.error("无法获取访问令牌，无法查询overpower！")
            return self._query_error("auth_required", "无法获取落雪授权，请私聊 Bot 发送 /bind 并完成授权。")

        url = "https://maimai.lxns.net/api/v0/user/chunithm/player/scores"
        headers = {
            "Authorization": token_data.get("token_type","") + " " + token_data.get("access_token","")
        }
        data = await self.get_from_developer_api(url=url, total_time=total_time, headers=headers, return_error=True)

        if self._is_query_error(data):
            logger.error("查询overpower失败！")
            return data
        if not isinstance(data, list):
            return self._query_error("api_error", "查询 OVERPOWER 失败，请稍后重试。")
        
        genre_list = []
        total_op = {}
        user_op = {}
        all_cnt = {}
        ajc_cnt = {}
        aj_cnt = {}
        fc_cnt = {}
        sssp_cnt = {}
        sss_cnt = {}

        for song in self.playable_song_map.values():
            # 紫谱
            if len(song.get("difficulties", [{}])) == 4:
                genre = song.get("genre", '未知')
                const = song.get("difficulties", [{}])[3].get("level_value", 0)
                if genre not in genre_list:
                    genre_list.append(genre)
                    total_op[genre] = 0
                    user_op[genre] = 0
                    all_cnt[genre] = 0
                    ajc_cnt[genre] = 0
                    aj_cnt[genre] = 0
                    fc_cnt[genre] = 0
                    sssp_cnt[genre] = 0
                    sss_cnt[genre] = 0
                total_op[genre] += (const + 3) * 5 # 单曲理论值OP = (定数 + 3) * 5
                all_cnt[genre] += 1

            # 黑谱
            if len(song.get("difficulties", [{}])) == 5:
                genre = song.get("genre", '未知')
                const = song.get("difficulties", [{}])[4].get("level_value", 0)
                if genre not in genre_list:
                    genre_list.append(genre)
                    total_op[genre] = 0
                    user_op[genre] = 0
                    all_cnt[genre] = 0
                    ajc_cnt[genre] = 0
                    aj_cnt[genre] = 0
                    fc_cnt[genre] = 0
                    sssp_cnt[genre] = 0
                    sss_cnt[genre] = 0
                total_op[genre] += (const + 3) * 5 # 单曲理论值OP = (定数 + 3) * 5
                all_cnt[genre] += 1

        genre_list = ["流行 & 动漫", "niconico", "东方Project", "其他游戏", "彩绿", "音击舞萌", "原创"]
        genre_list = [genre for genre in genre_list if genre in total_op]
        op_list = {} # 防止有重复的成绩，dict的格式为：song_id: (overpower, full_combo, rank)
        
        for score in self.valid_scores(data):
            song_id = score['id']
            level_index = score.get('level_index')
            overpower = self._score_op(score)
            full_combo = score.get('full_combo')
            rank = score.get('rank')
            if (level_index != 3 and level_index != 4) or song_id is None or overpower is None:
                continue
            # 必须要是最高难度
            if level_index != len(self.song_map[song_id].get("difficulties", [])) - 1:
                continue

            if song_id not in op_list:
                op_list[song_id] = (overpower, full_combo, rank)
            # 如果有重复成绩，保留更好的成绩
            elif op_list[song_id][0] < overpower:
                op_list[song_id] = (overpower, full_combo, rank)

        for key, value in op_list.items(): # value 为 (overpower, full_combo, rank)
            song_id = key
            overpower, full_combo, rank = value
            genre = self.song_map[song_id].get('genre', '未知')

            user_op[genre] += overpower

            if full_combo == "alljusticecritical":
                ajc_cnt[genre] += 1
                aj_cnt[genre] += 1
                fc_cnt[genre] += 1
            elif full_combo == "alljustice":
                aj_cnt[genre] += 1
                fc_cnt[genre] += 1
            elif full_combo == "fullcombo":
                fc_cnt[genre] += 1

            if rank == "sssp":
                sssp_cnt[genre] += 1
                sss_cnt[genre] += 1
            elif rank == "sss":
                sss_cnt[genre] += 1

        result = {
            "ALL": {
                "all": 0,
                "ajc": 0,
                "aj": 0,
                "fc": 0,
                "sssp": 0,
                "sss": 0,
                "user_op": 0,
                "total_op": 0
            }
        }
        
        for genre in genre_list:
            user_op[genre] = math.floor(user_op[genre] * 100 + 1e-7) / 100
            result[genre] = {
                "all": all_cnt[genre],
                "ajc": ajc_cnt[genre],
                "aj": aj_cnt[genre],
                "fc": fc_cnt[genre],
                "sssp": sssp_cnt[genre],
                "sss": sss_cnt[genre],
                "user_op": user_op[genre],
                "total_op": total_op[genre]
            }
            result["ALL"]['all'] += all_cnt[genre]
            result["ALL"]['ajc'] += ajc_cnt[genre]
            result["ALL"]['aj'] += aj_cnt[genre]
            result["ALL"]['fc'] += fc_cnt[genre]
            result["ALL"]['sssp'] += sssp_cnt[genre]
            result["ALL"]['sss'] += sss_cnt[genre]
            result["ALL"]['user_op'] += user_op[genre]
            result["ALL"]['total_op'] += total_op[genre]

        logger.info("计算OVERPOWER完成")

        return result
    
    def calc_overpower(self, score) -> float | None:
        row = next(self.valid_scores([score]), None)
        return self._score_op(row) if row else None

    @staticmethod
    def _score_op(score):
        score_point = score['score']
        const = score['level_value']
        rating = score.get('rating', 0)
        full_combo = score.get('full_combo', '')
        if not isinstance(const, (int, float)) or isinstance(const, bool) or not math.isfinite(const):
            return None
        if isinstance(score_point, bool) or not isinstance(score_point, int):
            return None
        if score_point < 0 or score_point > 1010000:
            return None

        # Below S, the observed game calculation truncates the play rating first.
        if score_point < 975000:
            return math.floor(rating * 100 + 1e-7) / 20

        # Integer units prevent binary float errors at score and display boundaries.
        # S: +.0002/point; SS: +.0005; SS+: +.001; SSS onward: +.0015.
        units = math.floor(const * 50000 + 0.5)

        if score_point >= 1007500:
            units += 100000 + (score_point - 1007500) * 15
        elif score_point >= 1005000:
            units += 75000 + (score_point - 1005000) * 10
        elif score_point >= 1000000:
            units += 50000 + (score_point - 1000000) * 5
        else:
            units += (score_point - 975000) * 2

        if score_point == 1010000:
            units += 12500
        elif full_combo == 'fullcombo':
            units += 5000
        elif full_combo in ('alljustice', 'alljusticecritical'):
            units += 10000

        # calc_op2: floor(raw / .005) * .005, before per-song selection or summation.
        # units are ten-thousandths; 50 units are exactly .005 OP.
        return math.floor(units / 50) / 200
    
    async def get_combo30(self, qq_number, combo, total_time=10):
        """读取全部成绩，按达成等级筛选、按定数取前 30 张谱面。"""
        ranks = {'fullcombo': 1, 'alljustice': 2, 'alljusticecritical': 3}
        required = ranks[combo]
        token = await self.get_access_token(qq_number)
        if self._is_query_error(token):
            return token
        if token is None:
            return self._query_error('auth_required', '请私聊 Bot 发送 /bind 并完成授权。')
        data = await self.get_from_developer_api(
            url='https://maimai.lxns.net/api/v0/user/chunithm/player/scores',
            total_time=total_time,
            headers={'Authorization': token.get('token_type', '') + ' ' + token.get('access_token', '')},
            return_error=True,
        )
        if self._is_query_error(data):
            return data
        if not isinstance(data, list):
            return self._query_error('api_error', '暂时无法获取全部成绩，请稍后重试。')
        charts = {}
        for item in self.valid_scores(data, require_rating=True):
            if ranks.get(item['full_combo'], 0) < required:
                continue
            key = (item['id'], item['level_index'])
            if key not in charts or (item['rating'], item['score']) > (charts[key]['rating'], charts[key].get('score', 0)):
                charts[key] = item
        selected = sorted(charts.values(), key=lambda item: (
            -item['level_value'], -item['rating'], -item.get('score', 0), item['id'], item['level_index']
        ))[:30]
        return {'bests': selected}

    def select_best30(self, data):
        """合并 bests 接口各版本成绩，按谱面去重后取 Rating Top 30。"""
        charts = {}
        for key in ('bests', 'new_bests', 'selections'):
            for score in self.valid_scores(data.get(key) or [], require_rating=True):
                chart = (score['id'], score.get('level_index', 0))
                if chart not in charts or score.get('rating', 0) > charts[chart].get('rating', 0):
                    charts[chart] = score
        return {'bests': sorted(charts.values(), key=lambda score: score.get('rating', 0), reverse=True)[:30]}

    async def get_max30(self):
        charts = []
        for song in self.playable_song_map.values():
            for difficulty in song['difficulties']:
                const = difficulty['level_value']
                charts.append(dict(
                    id=song['id'], song_name=song['title'],
                    level_index=difficulty['difficulty'], level_value=const,
                    score=1010000, rating=const + 2.15, full_combo='alljusticecritical',
                ))
        return {'bests': sorted(charts, key=lambda score: score['level_value'], reverse=True)[:30]}

    async def get_max_best(self):
        b30_list = []
        n20_list = []
        new_version1 = 24000 # X-VERSE
        new_version2 = 24500 # X-VERSE-X
        b30_lowest = 0
        n20_lowest = 0

        for song in self.playable_song_map.values():
            if song.get('id', 9999) >= 8000: # WE谱
                continue
            if song['version'] == new_version1 or song['version'] == new_version2:
                # 新曲
                for difficulty in song['difficulties']:
                    const = difficulty['level_value']
                    if const <= n20_lowest:
                        continue

                    if n20_list == []:
                        tmp_score = {
                            'id': song['id'],
                            'song_name': song['title'],
                            'level_index': difficulty['difficulty'],
                            'score': 1010000,
                            'level_value': difficulty['level_value'],
                            'rating': difficulty['level_value'] + 2.15,
                            'full_combo': 'alljusticecritical'
                        }
                        n20_list.insert(0, tmp_score)
                        continue
                    
                    index = 0
                    for score in n20_list:
                        if index >= 20:
                            break
                        if const <= score['level_value']:
                            index += 1
                            continue
                        tmp_score = {
                            'id': song['id'],
                            'song_name': song['title'],
                            'level_index': difficulty['difficulty'],
                            'score': 1010000,
                            'level_value': difficulty['level_value'],
                            'rating': difficulty['level_value'] + 2.15,
                            'full_combo': 'alljusticecritical'
                        }
                        n20_list.insert(index, tmp_score)
                        break
                    
                    if len(n20_list) >= 20:
                        n20_lowest = n20_list[19]['level_value']
            else:
                # 老曲
                for difficulty in song['difficulties']:
                    const = difficulty['level_value']
                    if const <= b30_lowest:
                        continue

                    if b30_list == []:
                        tmp_score = {
                            'id': song['id'],
                            'song_name': song['title'],
                            'level_index': difficulty['difficulty'],
                            'score': 1010000,
                            'level_value': difficulty['level_value'],
                            'rating': difficulty['level_value'] + 2.15,
                            'full_combo': 'alljusticecritical'
                        }
                        b30_list.insert(0, tmp_score)
                        continue
                    
                    index = 0
                    for score in b30_list:
                        if index >= 30:
                            break
                        if const <= score['level_value']:
                            index += 1
                            continue
                        tmp_score = {
                            'id': song['id'],
                            'song_name': song['title'],
                            'level_index': difficulty['difficulty'],
                            'score': 1010000,
                            'level_value': difficulty['level_value'],
                            'rating': difficulty['level_value'] + 2.15,
                            'full_combo': 'alljusticecritical'
                        }
                        b30_list.insert(index, tmp_score)
                        break
                    
                    if len(b30_list) >= 30:
                        b30_lowest = b30_list[29]['level_value']

        return {"bests": b30_list[:30], "new_bests": n20_list[:20]}
    
    def get_dsb(self, param):
        min_const, max_const = self.level_map.get(param, (0, 0))
        song_list = {}
        const = max_const
        while const >= min_const:
            const = round(const, 1) # 避免浮点数精度问题
            song_list[const] = []
            const -= 0.1

        for song in self.playable_song_map.values():
            song_id = song.get('id', 9999)
            title = song.get('title', 'UNKNOWN')
            if song_id >= 8000: # WE谱
                continue
            for difficulty in song['difficulties']:
                const = difficulty['level_value']
                const = round(const, 1) # 避免浮点数精度问题
                if const < min_const or const > max_const:
                    continue
                song_info = {
                    'id': song_id,
                    'title': title,
                    'level_index': difficulty['difficulty']
                }
                song_list[const].append(song_info)

        song_list = {k: v for k, v in song_list.items() if v} # 过滤掉没有歌曲的定数

        return song_list
    
    async def get_list(self, param, qq_number, total_time=10, no_const=False, no_level=False):
        param = param.strip().lower()
        if no_const and no_level:
            return self._query_error(
                "invalid_param",
                "noconst 和 nolevel 选项不能同时使用。"
            )
        if no_const and not re.fullmatch(r"(?:[1-9]|1[0-6])\+?", param):
            return self._query_error(
                "invalid_param",
                "noconst 选项仅适用于整数等级，例如 /list 14 -noconst。"
            )
        if no_level and param not in ("ult", "ultima") and not any(param in aliases for aliases in self.version_abbr.values()):
            return self._query_error(
                "invalid_param",
                "nolevel 选项仅适用于版本或 ULTIMA 查询，例如 /list ult -nolevel。"
            )
        if param in ('ult', 'ultima'):
            return await self._get_list_grouped(
                param, qq_number, total_time, no_level=no_level, ultima_only=True
            )
        min_const, max_const = self.level_map.get(param, (0, 0))
        if min_const != 0 or max_const != 0:
            return await self.get_list_level(
                param, qq_number, total_time, no_const=no_const
            )
        if any(param in aliases for aliases in self.version_abbr.values()):
            return await self.get_list_version(
                param, qq_number, total_time, no_level=no_level
            )
        return self._query_error(
            "invalid_param",
            "难度、定数或版本参数不正确，请检查输入后重试。"
        )

    async def get_list_level(self, param, qq_number, total_time=10, no_const=False):
        token_data = await self.get_access_token(qq_number)

        if self._is_query_error(token_data):
            return token_data
        if token_data is None:
            logger.error("无法获取访问令牌，无法查询overpower！")
            return self._query_error("auth_required", "无法获取落雪授权，请私聊 Bot 发送 /bind 并完成授权。")

        url = "https://maimai.lxns.net/api/v0/user/chunithm/player/scores"
        headers = {
            "Authorization": token_data.get("token_type","") + " " + token_data.get("access_token","")
        }
        data = await self.get_from_developer_api(url=url, total_time=total_time, headers=headers, return_error=True)

        if self._is_query_error(data):
            logger.error("查询list失败！")
            return data
        if not isinstance(data, list):
            return self._query_error("api_error", "查询 list 失败，请稍后重试。")

        min_const, max_const = self.level_map.get(param, (0, 0))
        song_list = {}
        const = max_const
        while const >= min_const:
            const = round(const, 1) # 避免浮点数精度问题
            song_list[const] = {
                'songs': {},
                'count': {
                    'all': 0,
                    'ajc': 0,
                    'aj': 0,
                    'fc': 0,
                    'sssp': 0,
                    'sss': 0,
                    'ssp': 0,
                    'total_op': 0,
                    'user_op': 0
                }
            }
            const -= 0.1

        for song in self.playable_song_map.values():
            song_id = song.get('id', 9999)
            title = song.get('title', 'UNKNOWN')
            if song_id >= 8000: # WE谱
                continue
            for difficulty in song['difficulties']:
                const = difficulty['level_value']
                const = round(const, 1) # 避免浮点数精度问题
                if const < min_const or const > max_const:
                    continue
                level_index = difficulty['difficulty']

                song_list[const]['songs'][(song_id, level_index)] = {
                    'id': song_id,
                    'level_index': level_index,
                    'score': 0,
                    'full_combo': None,
                    'user_op': 0
                }

                if level_index == len(song.get('difficulties', [])) - 1: # 最高难度
                    song_list[const]['count']['total_op'] += (const + 3) * 5

        song_list = {k: v for k, v in song_list.items() if v['songs'] != {}} # 过滤掉没有歌曲的定数
        if not song_list:
            return self._query_error(
                "no_songs",
                "当前曲目数据中没有符合该定数范围的歌曲，请刷新曲目数据后重试。"
            )

        for score in self.valid_scores(data):
            song_id = score['id']
            level_index = score.get('level_index', 0)
            const = self.song_map[song_id]['difficulties'][level_index].get('level_value', 0)
            const = round(const, 1) # 避免浮点数精度问题
            score_point = score.get('score', 0)
            full_combo = score.get('full_combo', '')
            if const < min_const or const > max_const:
                continue
            if (song_id, level_index) not in song_list[const]['songs']:
                continue
            if score_point > song_list[const]['songs'][(song_id, level_index)]['score']:
                song_list[const]['songs'][(song_id, level_index)]['score'] = score_point
            if self.fullcombo_rank[full_combo] > self.fullcombo_rank[song_list[const]['songs'][(song_id, level_index)]['full_combo']]:
                song_list[const]['songs'][(song_id, level_index)]['full_combo'] = full_combo
            song_list[const]['songs'][(song_id, level_index)]['user_op'] = max(song_list[const]['songs'][(song_id, level_index)]['user_op'], self._score_op(score))

        for const, data in song_list.items():
            songs = data['songs']
            for song_id, level_index in songs:
                score_point = songs[(song_id, level_index)]['score']
                full_combo = songs[(song_id, level_index)]['full_combo']
                song_list[const]['count']['all'] += 1

                if full_combo == "alljusticecritical":
                    song_list[const]['count']['ajc'] += 1
                    song_list[const]['count']['aj'] += 1
                    song_list[const]['count']['fc'] += 1
                elif full_combo == "alljustice":
                    song_list[const]['count']['aj'] += 1
                    song_list[const]['count']['fc'] += 1
                elif full_combo == "fullcombo":
                    song_list[const]['count']['fc'] += 1

                if score_point >= 1009000:
                    song_list[const]['count']['sssp'] += 1
                if score_point >= 1007500:
                    song_list[const]['count']['sss'] += 1
                if score_point >= 1005000:
                    song_list[const]['count']['ssp'] += 1

                if level_index == len(self.song_map[song_id].get('difficulties', [])) - 1: # 最高难度
                    song_list[const]['count']['user_op'] += songs[(song_id, level_index)]['user_op']

            song_list[const]['count']['user_op'] = math.floor(song_list[const]['count']['user_op'] * 100 + 1e-7) / 100 # 总OP向下取整保留两位小数

            # 按分数排序
            sorted_songs = sorted(
                songs.items(),
                key=lambda item: item[1].get('score', 0),
                reverse=True
            )
            data['songs'] = dict(sorted_songs)

        if no_const:
            merged_count = {
                'all': 0,
                'ajc': 0,
                'aj': 0,
                'fc': 0,
                'sssp': 0,
                'sss': 0,
                'ssp': 0,
                'total_op': 0,
                'user_op': 0
            }
            merged_songs = {}
            for value in song_list.values():
                merged_songs.update(value['songs'])
                for key in merged_count:
                    merged_count[key] += value['count'][key]

            merged_count['user_op'] = math.floor(merged_count['user_op'] * 100 + 1e-7) / 100
            merged_songs = dict(sorted(
                merged_songs.items(),
                key=lambda item: item[1].get('score', 0),
                reverse=True
            ))
            return {param: {'songs': merged_songs, 'count': merged_count}}

        return song_list
    
    async def get_list_version(self, param, qq_number, total_time=10, no_level=False):
        return await self._get_list_grouped(param, qq_number, total_time, no_level=no_level)

    async def _get_list_grouped(self, param, qq_number, total_time=10, no_level=False, ultima_only=False):
        """版本查询与 ULTIMA 查询共用等级分组、成绩合并及统计。"""
        version = 0
        for key, value in self.version_abbr.items():
            if param in value:
                version = key
                break
        if version == 0 and not ultima_only:
            logger.error("版本参数错误！")
            return self._query_error(
                "invalid_param",
                "版本参数不正确，请检查版本名称后重试。"
            )
        version_name = "ULT" if ultima_only else self.version_abbr_map.get(version, "未知版本")

        token_data = await self.get_access_token(qq_number)

        if self._is_query_error(token_data):
            return token_data
        if token_data is None:
            logger.error("无法获取访问令牌，无法查询overpower！")
            return self._query_error("auth_required", "无法获取落雪授权，请私聊 Bot 发送 /bind 并完成授权。")

        url = "https://maimai.lxns.net/api/v0/user/chunithm/player/scores"
        headers = {
            "Authorization": token_data.get("token_type","") + " " + token_data.get("access_token","")
        }
        data = await self.get_from_developer_api(url=url, total_time=total_time, headers=headers, return_error=True)

        if self._is_query_error(data):
            logger.error("查询list失败！")
            return data
        if not isinstance(data, list):
            return self._query_error("api_error", "查询 list 失败，请稍后重试。")
        
        song_list = {}
        level = 16
        while level >= 1:
            song_list[str(level) + "+"] = {
                'songs': {},
                'count': {
                    'all': 0,
                    'ajc': 0,
                    'aj': 0,
                    'fc': 0,
                    'sssp': 0,
                    'sss': 0,
                    'ssp': 0,
                    'total_op': 0,
                    'user_op': 0
                }
            }
            song_list[str(level)] = {
                'songs': {},
                'count': {
                    'all': 0,
                    'ajc': 0,
                    'aj': 0,
                    'fc': 0,
                    'sssp': 0,
                    'sss': 0,
                    'ssp': 0,
                    'total_op': 0,
                    'user_op': 0
                }
            }
            level -= 1

        for song in self.playable_song_map.values():
            song_id = song.get('id', 9999)
            if song_id >= 8000: # WE谱
                continue
            if not ultima_only and song.get('version', 0) != version: # 版本查询才限制版本
                continue
            for difficulty in song['difficulties']:
                level_index = difficulty['difficulty']
                if (ultima_only and level_index != 4) or (not ultima_only and level_index < 3):
                    continue
                level = difficulty['level']
                const = difficulty['level_value']
                const = round(const, 1) # 避免浮点数精度问题
                song_list[level]['songs'][(song_id, level_index)] = {
                    'id': song_id,
                    'level_index': level_index,
                    'score': 0,
                    'full_combo': None,
                    'user_op': 0
                }

                if level_index == len(song.get('difficulties', [])) - 1: # 最高难度
                    song_list[level]['count']['total_op'] += (const + 3) * 5

        song_list = {k: v for k, v in song_list.items() if v['songs'] != {}} # 过滤掉没有歌曲的难度
        if not song_list:
            return self._query_error(
                "no_songs",
                "当前曲目数据中没有 ULTIMA 谱面。" if ultima_only else "当前曲目数据中没有符合该版本的歌曲，请刷新曲目数据后重试。"
            )

        for score in self.valid_scores(data):
            song_id = score['id']
            level_index = score.get('level_index', 0)
            if not isinstance(level_index, int) or not 0 <= level_index < len(self.song_map[song_id]['difficulties']):
                continue
            if ultima_only and level_index != 4:
                continue
            level = self.song_map[song_id]['difficulties'][level_index].get('level', "0")
            score_point = score.get('score', 0)
            full_combo = score.get('full_combo', '')
            if level not in song_list:
                continue
            if (song_id, level_index) not in song_list[level]['songs']:
                continue
            if score_point > song_list[level]['songs'][(song_id, level_index)]['score']:
                song_list[level]['songs'][(song_id, level_index)]['score'] = score_point
            if self.fullcombo_rank.get(full_combo, 0) > self.fullcombo_rank[song_list[level]['songs'][(song_id, level_index)]['full_combo']]:
                song_list[level]['songs'][(song_id, level_index)]['full_combo'] = full_combo
            song_list[level]['songs'][(song_id, level_index)]['user_op'] = max(song_list[level]['songs'][(song_id, level_index)]['user_op'], self._score_op(score))

        for level, data in song_list.items():
            songs = data['songs']
            for song_id, level_index in songs:
                score_point = songs[(song_id, level_index)]['score']
                full_combo = songs[(song_id, level_index)]['full_combo']
                song_list[level]['count']['all'] += 1

                if full_combo == "alljusticecritical":
                    song_list[level]['count']['ajc'] += 1
                    song_list[level]['count']['aj'] += 1
                    song_list[level]['count']['fc'] += 1
                elif full_combo == "alljustice":
                    song_list[level]['count']['aj'] += 1
                    song_list[level]['count']['fc'] += 1
                elif full_combo == "fullcombo":
                    song_list[level]['count']['fc'] += 1

                if score_point >= 1009000:
                    song_list[level]['count']['sssp'] += 1
                if score_point >= 1007500:
                    song_list[level]['count']['sss'] += 1
                if score_point >= 1005000:
                    song_list[level]['count']['ssp'] += 1

                if level_index == len(self.song_map[song_id].get('difficulties', [])) - 1: # 最高难度
                    song_list[level]['count']['user_op'] += songs[(song_id, level_index)]['user_op']

            song_list[level]['count']['user_op'] = math.floor(song_list[level]['count']['user_op'] * 100 + 1e-7) / 100 # 总OP向下取整保留两位小数

            # 按分数排序
            sorted_songs = sorted(
                songs.items(),
                key=lambda item: item[1].get('score', 0),
                reverse=True
            )
            data['songs'] = dict(sorted_songs)

        if no_level:
            merged_count = {
                'all': 0,
                'ajc': 0,
                'aj': 0,
                'fc': 0,
                'sssp': 0,
                'sss': 0,
                'ssp': 0,
                'total_op': 0,
                'user_op': 0
            }
            merged_songs = {}
            for value in song_list.values():
                merged_songs.update(value['songs'])
                for key in merged_count:
                    merged_count[key] += value['count'][key]

            merged_count['user_op'] = math.floor(
                merged_count['user_op'] * 100 + 1e-7
            ) / 100
            merged_songs = dict(sorted(
                merged_songs.items(),
                key=lambda item: item[1].get('score', 0),
                reverse=True
            ))
            return {version_name: {'songs': merged_songs, 'count': merged_count}}

        return song_list
