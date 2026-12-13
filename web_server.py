"""
Web 服务器 - 处理 OAuth 回调
"""
from flask import Flask, request
from werkzeug.serving import make_server
import threading
from astrbot.api import logger
from urllib.parse import urlencode
import asyncio

from .resource_manager import ResourceManager

class OAuthWebServer:
    """OAuth Web 服务器类"""
    
    def __init__(self, resource_manager, host='127.0.0.1', port=5001):
        """
        初始化 Web 服务器
        
        Args:
            resource_manager: ResourceManager 实例
            host: 监听地址
            port: 监听端口
        """
        self.res_mgr = resource_manager
        self.host = host
        self.port = port
        self.app = Flask(__name__)
        self._setup_routes()
        self.server_thread = None
        self._server = None
        self._lifecycle_lock = threading.Lock()
        self._stopping = threading.Event()
        
    def _setup_routes(self):
        """设置路由"""
        
        @self.app.route('/')
        def home():
            """首页 - 获取授权码"""
            if self._stopping.is_set():
                return "授权服务正在重启，请稍后重新发送 /bind。", 503
            state = (request.args.get('state') or '').strip() # 用户QQ号
            code = (request.args.get('code') or '').strip() # 授权码
            
            if code and state:
                # 如果有 code 和 state，说明是授权回调
                logger.info("收到授权回调")
                state = self.res_mgr.decode(state)  # 解码回QQ号
                try:
                    # 在同步函数中调用异步方法
                    success = asyncio.run(self.res_mgr.handle_oauth(qq_number=state, code=code))
                    if success:
                        # 二次校验：必须能从DB读回token，才算真正授权成功
                        token_data = self.res_mgr.get_token(state)
                        if token_data and token_data.get('access_token'):
                            logger.info(f"OAuth回调二次校验通过，DB路径: {self.res_mgr.db_file}")
                            return "✅ 授权成功！"

                        logger.error(f"OAuth回调二次校验失败，DB中仍无token，DB路径: {self.res_mgr.db_file}")
                        return "❌ 授权失败：回调后未在数据库中读到token。"
                    return "❌ 授权失败：token保存失败或授权码无效，请查看日志。"
                except Exception as e:
                    logger.error(f"处理授权失败: {e}")
                    return f"❌ 授权失败: {str(e)}"
            else:
                logger.info("授权失败：没有收到code或state")
                return "授权失败"
        
    
    def start(self):
        """启动 Web 服务器（非阻塞）"""
        with self._lifecycle_lock:
            if self.server_thread and self.server_thread.is_alive():
                logger.warning("Web 服务器已在运行")
                return
            # 同步绑定端口：失败时直接报告，不留下假启动状态。
            try:
                server = make_server(self.host, self.port, self.app, threaded=True)
            except (OSError, SystemExit) as exc:
                raise RuntimeError(f"无法启动 OAuth 回调服务，请检查 {self.host}:{self.port} 是否被占用") from exc
            # server_close 必须等待已有回调线程结束，才能关闭 ResourceManager。
            server.daemon_threads = False
            server.block_on_close = True
            self._stopping.clear()
            thread = threading.Thread(
                target=server.serve_forever, kwargs={'poll_interval': 0.1},
                name='chunithm-oauth', daemon=True,
            )
            try:
                thread.start()
            except BaseException:
                self._stopping.set()
                server.server_close()
                raise
            self._server = server
            self.server_thread = thread
        logger.info(
            f"✅ OAuth 回调服务已启动（内部地址 http://{self.host}:{self.port}，"
            "公网 HTTPS 地址由宝塔 Nginx 提供）"
        )
    
    def stop(self):
        """停止监听并等待在途回调；由 Bot 在线程中调用，避免阻塞事件循环。"""
        with self._lifecycle_lock:
            self._stopping.set()
            server = self._server
            if server is None:
                return
            server.shutdown()
            self.server_thread.join()
            server.server_close()
            self._server = None
            self.server_thread = None
            logger.info("OAuth 回调服务已停止，端口已释放")
