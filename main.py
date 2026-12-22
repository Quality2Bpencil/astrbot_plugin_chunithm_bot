from astrbot.api.event import filter, AstrMessageEvent, MessageEventResult
from astrbot.api.star import Context, Star, register
from astrbot.api import logger
from astrbot.core.utils.astrbot_path import get_astrbot_data_path
import astrbot.api.message_components as Comp
from astrbot.api.event import MessageChain
import aiohttp
import asyncio
import re
import os
import uuid
from pathlib import Path
from thefuzz import fuzz

from .resource_manager import ResourceManager
from .image_generator import ImageGenerator
from .web_server import OAuthWebServer
from .feishu_bitable import FeishuAPIError, generate_ranked_tables_image

@register("chunithm_bot", "Ku2uka", "CHUNITHM机器人", "1.0.1")
class ChunithmBot(Star):
    def __init__(self, context: Context):
        super().__init__(context)
        data_root = Path(get_astrbot_data_path())
        self.res_mgr = ResourceManager("astrbot_plugin_chunithm_bot", data_root)
        self.img_gen = ImageGenerator("astrbot_plugin_chunithm_bot", self.res_mgr, data_root)
        # Flask 只监听本机的 5001 端口；公网 HTTPS 由宝塔 Nginx
        # 反向代理到 http://127.0.0.1:5001，避免 Flask 与 Nginx 抢占端口。
        self.web_server = OAuthWebServer(
            self.res_mgr,
            host="127.0.0.1",
            port=5001,
        )
    
    async def initialize(self):
        """初始化加载数据"""
        await self.res_mgr.load_data()
        logger.info(f"导入曲目列表成功，共 {len(self.res_mgr.songs)} 首歌曲")

        self.res_mgr.load_config()
        logger.info(f"导入config成功！")

        self.web_server.start()
        logger.info(f"启动OAuth网页成功")

    async def terminate(self):
        # 先停止回调入口并等待在途授权，再释放它依赖的 HTTP 客户端。
        await asyncio.to_thread(self.web_server.stop)
        await self.res_mgr.close()

    @staticmethod
    def _get_query_error_message(result):
        if not isinstance(result, dict):
            return None
        error = result.get("_error")
        if isinstance(error, dict):
            return error.get("message") or "查询失败，请稍后重试。"
        return None

    @staticmethod
    def _image_chain_result(event, image_path, text=None):
        """使用消息链发送图文，引用原消息交由 Bot 的全局设置处理。"""
        components = []
        if text:
            components.append(Comp.Plain(text))
        components.append(Comp.Image.fromFileSystem(str(image_path)))
        return event.chain_result(components)

    @staticmethod
    def _quoted_image_result(event, image_path):
        """纯图片回复显式引用触发消息。"""
        reply_id = getattr(getattr(event, "message_obj", None), "message_id", None)
        components = [Comp.Reply(id=str(reply_id))] if reply_id is not None else []
        components.append(Comp.Image.fromFileSystem(str(image_path)))
        return event.chain_result(components)

    @filter.command("random")
    async def cmd_random(self, event: AstrMessageEvent):
        """随机抽取指定难度或定数范围内的一个谱面。"""
        arguments = event.message_str.split()[1:]
        try:
            selected = self.res_mgr.get_random_chart(arguments)
        except ValueError as exc:
            yield event.plain_result(str(exc))
            return
        if not self.res_mgr.songs:
            yield event.plain_result("曲目数据尚未加载，请稍后重试。")
            return
        if selected is None:
            yield event.plain_result("没有找到符合该难度或定数范围的谱面，请调整范围后重试。")
            return
        song, chart = selected
        image_path = await self.img_gen.create_song_info_image(song)
        if not image_path or not os.path.exists(image_path):
            yield event.plain_result("图片生成失败，请稍后重试。")
            return
        text = f"c{song['id']} - {song['title']} [{self.res_mgr.DIFFICULTY_NAMES[chart['difficulty']]}]\n"
        yield self._image_chain_result(event, image_path, text)
        self.res_mgr.cleanup_old_files()
    
    def search_song(self, keyword, threshold=60):
        """
        搜索歌曲（按优先级：完全匹配 > 包含匹配 > 模糊匹配）
        
        Args:
            keyword: 搜索关键词
            threshold: 模糊匹配阈值 (0-100)
        
        Returns:
            list: 匹配的歌曲列表（按分数排序）
        """
        if not keyword or not self.res_mgr.songs:
            return []
        
        keyword = keyword.lower().strip()
        scored_results = []
        
        for song in self.res_mgr.songs:
            # 跳过特定ID范围的歌曲（保留你的逻辑）
            if song.get('id', 9999) >= 8000:
                continue

            title = song.get('title', '').lower()
            aliases = [a.lower() for a in song.get('aliases', [])]
            
            score = 0

            # 0. 通过ID搜索（格式：c1234）
            if keyword == 'c' + str(song.get('id', 9999)):
                score = 100
            
            # 1. 完全匹配曲名 (100分)
            elif keyword == title:
                score = 100
            
            # 2. 完全匹配别称 (95分)
            elif keyword in aliases:
                score = 95
            
            # 3. 关键词在曲名中 (90分)
            elif keyword in title:
                score = 90
            
            # 4. 关键词在别称中 (85分)
            elif any(keyword in alias for alias in aliases):
                score = 85
            
            # 5. 模糊匹配 (最高89分)
            else:
                # 和曲名模糊匹配
                title_score = fuzz.token_sort_ratio(keyword, title)
                # 和别称模糊匹配
                alias_scores = [fuzz.token_sort_ratio(keyword, alias) for alias in aliases]
                alias_score = max(alias_scores) if alias_scores else 0
                
                raw_score = max(title_score, alias_score)
                score = min(raw_score, 89)  # 模糊匹配不超过89分
            
            # 只有分数达到阈值才加入结果
            if score >= threshold:
                scored_results.append((score, song))
        
        # 按分数从高到低排序
        scored_results.sort(key=lambda x: x[0], reverse=True)
        
        # 只选出分数最高的曲子（可以并列）
        result = []
        if scored_results:
            max_score = scored_results[0][0]
            for score, song in scored_results:
                if score < max_score:
                    break
                result.append(song)
        
        return result
    
    @filter.regex(r"^(.*?)是什么歌$")
    async def cmd_search(self, event: AstrMessageEvent):
        '''搜索歌曲。用法：xxx是什么歌'''      
        # 从消息文本中提取关键词
        message = event.message_str.strip()
        
        match = re.search(r"^(.*?)是什么歌$", message)
        if not match:
            return
        
        keyword = match.group(1).strip()

        # 确保数据已加载
        if not self.res_mgr.songs:
            yield event.plain_result("数据正在加载中，请稍后重试...")
            return
            
        # 执行搜索
        results = self.search_song(keyword)
        
        if not results:
            yield event.plain_result(f"没有找到相关的歌曲")
            return
        
        # 构建回复
        if len(results) == 1: # 只有一个结果时，回复带曲绘的消息链
            song = results[0]
            song_id = song.get('id', 0)
            title = song.get('title', '未知曲名')
            # 文字部分
            text_part = f"c{song_id} - {title}\n"
            # 信息图
            img_path = await self.img_gen.create_song_info_image(results[0])

            # 发送图文消息
            yield event.chain_result([
                Comp.Plain(text_part),
                Comp.Image.fromFileSystem(str(img_path))  # 从本地调用
            ])
            
        else:
            text_part = f"搜索到了 {len(results)} 首不同的曲目：\n"
            for song in results:
                song_id = song.get('id', 0)
                title = song.get('title', '未知曲名')
                text_part += f"c{song_id} - {title}\n"
            yield event.plain_result(text_part)

    @filter.command("dsb")
    async def cmd_dsb(self, event: AstrMessageEvent):
        """生成定数表。用法：/dsb [难度或定数]"""
        full_message = event.message_str
        parts = full_message.split()
        if len(parts) >= 2:
            param = parts[1]  # 获取难度或定数参数

            song_list = self.res_mgr.get_dsb(param)

            if song_list is None or song_list == {}:
                yield event.plain_result("未找到符合条件的歌曲，请检查输入的难度或定数是否正确。")
                return

            # 调用create_dsb生成图片
            image_path = await self.img_gen.create_dsb_image(data=song_list)
            
            # 检查图片是否生成成功
            if image_path and os.path.exists(image_path):
                # 返回图片
                yield self._quoted_image_result(event, image_path)
                
                # 清理临时文件
                self.res_mgr.cleanup_old_files()
            else:
                yield event.plain_result("图片生成失败")
        else:
            yield event.plain_result("指令格式错误，正确格式：/dsb [难度或定数]")

    @filter.command("bind")
    async def cmd_bind(self, event: AstrMessageEvent):
        """绑定落雪账号。用法：/bind"""
        full_message = event.message_str
        parts = full_message.split()
        qq_number = str(event.get_sender_id())
        status = await self.res_mgr.bind_by_qq(qq_number)
        if status == None:
            reply = "你的落雪账号没有绑定你的QQ账号！请前往 落雪官网 -> 账号详情 -> 第三方应用 -> 第三方账号绑定 以绑定你的QQ账号！\n"
        else:
            reply = "好友码绑定成功！\n"

        if event.is_private_chat():
            oauth_link = self.res_mgr.oauth_app.get('oauth_link') + self.res_mgr.encode(qq_number)
            reply += f"如果想要使用完整功能（如/list），请点击以下链接以授权：\n{oauth_link}\n"
        else:
            reply += "如果想要使用完整功能（如/list），请与Bot私聊（注意是私聊！），并发送 /bind 来获取授权链接！"

        yield event.plain_result(reply)

    async def _get_best_result(self, event: AstrMessageEvent, best30_only=False):
        """查询best成绩的核心逻辑，返回 (error_msg, image_path)"""
        qq_number = str(event.get_sender_id())
        friend_code = await self.res_mgr.get_friend_code(qq_number)
        if friend_code is None:
            return "你还未绑定你的账号！", None
        data = await self.res_mgr.get_b30(friend_code)
        error = self._get_query_error_message(data)
        if error:
            return error, None
        if data is None:
            return "暂时无法获取 B30 成绩，请稍后重试。", None
        if best30_only:
            data = self.res_mgr.select_best30(data)
        player = await self.res_mgr.get_player(friend_code)
        if player is None:
            return "你的账号数据异常！", None
        image_path = await self.img_gen.create_b30_image(
            data, player_name=player.get("name", "CHUNITHM"),
            rating_possession=player.get("rating_possession", "normal"),
            best30_only=best30_only,
        )
        return None, image_path

    @filter.command("help")
    async def cmd_help(self, event: AstrMessageEvent):
        """显示帮助信息。用法：/help"""
        image_path = str(self.res_mgr.help_image)
        yield self._quoted_image_result(event, image_path)

    @filter.command("sxcz4th")
    async def cmd_sxcz4th(self, event: AstrMessageEvent):
        """生成 SXCZ 第四届排名图片，并引用触发命令的消息。"""
        output_path = self.res_mgr.temp_dir / f"sxcz4th_{uuid.uuid4().hex}.png"
        try:
            image_path = await asyncio.to_thread(generate_ranked_tables_image, output_path)
        except (FeishuAPIError, OSError, ValueError, KeyError) as exc:
            logger.error(f"生成 SXCZ 第四届排名图片失败: {exc}")
            yield event.plain_result("图片生成失败，请稍后重试。")
            return
        reply_id = getattr(getattr(event, "message_obj", None), "message_id", None)
        components = [Comp.Reply(id=str(reply_id))] if reply_id else []
        components.append(Comp.Image.fromFileSystem(str(image_path)))
        yield event.chain_result(components)
        self.res_mgr.cleanup_old_files()

    async def _combo30_result(self, event, combo, title):
        qq_number = str(event.get_sender_id())
        friend_code = await self.res_mgr.get_friend_code(qq_number)
        if friend_code is None:
            return event.plain_result('无法获取好友码，请确认落雪账号绑定。')
        data = await self.res_mgr.get_combo30(qq_number, combo)
        error = self._get_query_error_message(data)
        if error:
            return event.plain_result(error)
        if not data or not data.get('bests'):
            return event.plain_result(f'没有符合 {title} 条件的成绩。')
        player = await self.res_mgr.get_player(friend_code, return_error=True)
        error = self._get_query_error_message(player)
        if error:
            return event.plain_result(error)
        if player is None:
            return event.plain_result('暂时无法获取玩家信息，请稍后重试。')
        image_path = await self.img_gen.create_b30_image(
            data, player_name=player.get('name', 'CHUNITHM'),
            rating_possession=player.get('rating_possession', 'normal'),
            best30_only=True, best30_title=title,
        )
        return self._quoted_image_result(event, image_path)

    @filter.command('ajc30')
    async def cmd_ajc30(self, event: AstrMessageEvent):
        yield await self._combo30_result(event, 'alljusticecritical', 'AJC 30')
        self.res_mgr.cleanup_old_files()

    @filter.command('aj30')
    async def cmd_aj30(self, event: AstrMessageEvent):
        yield await self._combo30_result(event, 'alljustice', 'AJ 30')
        self.res_mgr.cleanup_old_files()

    @filter.command('fc30')
    async def cmd_fc30(self, event: AstrMessageEvent):
        yield await self._combo30_result(event, 'fullcombo', 'FC 30')
        self.res_mgr.cleanup_old_files()

    @filter.command("b30")
    async def cmd_b30(self, event: AstrMessageEvent):
        """查询b30。用法：/b30"""
        error, image_path = await self._get_best_result(event, best30_only=True)
        if error:
            yield event.plain_result(error)
        else:
            yield self._quoted_image_result(event, image_path)
            # 清理临时文件
            self.res_mgr.cleanup_old_files()

    @filter.command("b50")
    async def cmd_b50(self, event: AstrMessageEvent):
        """查询b50。用法：/b50"""
        error, image_path = await self._get_best_result(event)
        if error:
            yield event.plain_result(error)
        else:
            yield self._quoted_image_result(event, image_path)
            # 清理临时文件
            self.res_mgr.cleanup_old_files()

    async def _get_max_best(self, event: AstrMessageEvent, best30_only=False):
        """查询理论b30"""
        data = await self.res_mgr.get_max30() if best30_only else await self.res_mgr.get_max_best()
        image_path = await self.img_gen.create_b30_image(data, player_name="Max Rating", best30_only=best30_only)
        if image_path is None:
            return "查询理论Rating失败！", None
        else:
            return None, image_path

    @filter.command("max30")
    async def cmd_max30(self, event: AstrMessageEvent):
        """查询理论b30。用法：/max30"""
        error, image_path = await self._get_max_best(event, best30_only=True)
        if error:
            yield event.plain_result(error)
        else:
            yield self._quoted_image_result(event, image_path)
            # 清理临时文件
            self.res_mgr.cleanup_old_files()

    @filter.command("max50")
    async def cmd_max50(self, event: AstrMessageEvent):
        """查询理论b50。用法：/max50"""
        error, image_path = await self._get_max_best(event)
        if error:
            yield event.plain_result(error)
        else:
            yield self._quoted_image_result(event, image_path)
            # 清理临时文件
            self.res_mgr.cleanup_old_files()

    @filter.command("overpower")
    async def cmd_overpower(self, event: AstrMessageEvent):
        """查询overpower。用法：/overpower"""
        qq_number = str(event.get_sender_id())
        friend_code = await self.res_mgr.get_friend_code(qq_number)
        if friend_code is None:
            yield event.plain_result("你还未绑定你的账号！")
            return
        full_message = event.message_str
        parts = full_message.split()
        if len(parts) <= 1 or (len(parts) >= 2 and parts[1] == 'level'):
            data = await self.res_mgr.get_overpower_level(qq_number)
            error_message = self._get_query_error_message(data)
            if error_message:
                yield event.plain_result(error_message)
                return
            player = await self.res_mgr.get_player(friend_code)
            if data is None or player is None:
                yield event.plain_result("没有查询到账号数据，请确认已绑定 QQ 且落雪账号已同步中二节奏成绩。")
                return
            image_path = await self.img_gen.create_overpower_image(data=data, player_name=player.get("name", "CHUNITHM"), arg="level", rating_possession=player.get("rating_possession", "normal"))
            yield self._quoted_image_result(event, image_path)
            self.res_mgr.cleanup_old_files()
        elif parts[1] == 'version' or parts[1] == 'ver':
            data = await self.res_mgr.get_overpower_version(qq_number)
            error_message = self._get_query_error_message(data)
            if error_message:
                yield event.plain_result(error_message)
                return
            player = await self.res_mgr.get_player(friend_code)
            if data is None or player is None:
                yield event.plain_result("没有查询到账号数据，请确认已绑定 QQ 且落雪账号已同步中二节奏成绩。")
                return
            image_path = await self.img_gen.create_overpower_image(data=data, player_name=player.get("name", "CHUNITHM"), arg="version", rating_possession=player.get("rating_possession", "normal"))
            yield self._quoted_image_result(event, image_path)
            self.res_mgr.cleanup_old_files()
        elif parts[1] == 'genre' or parts[1] == 'type':
            data = await self.res_mgr.get_overpower_genre(qq_number)
            error_message = self._get_query_error_message(data)
            if error_message:
                yield event.plain_result(error_message)
                return
            player = await self.res_mgr.get_player(friend_code)
            if data is None or player is None:
                yield event.plain_result("没有查询到账号数据，请确认已绑定 QQ 且落雪账号已同步中二节奏成绩。")
                return
            image_path = await self.img_gen.create_overpower_image(data=data, player_name=player.get("name", "CHUNITHM"), arg="genre", rating_possession=player.get("rating_possession", "normal"))
            yield self._quoted_image_result(event, image_path)
            self.res_mgr.cleanup_old_files()
        else:
            yield event.plain_result("指令格式错误，正确格式：/overpower level/version/genre")

    @filter.command("list")
    async def cmd_list(self, event: AstrMessageEvent):
        """查询list。用法：/list"""
        qq_number = str(event.get_sender_id())
        logger.info(f"用户 {qq_number} 请求查询list")
        friend_code = await self.res_mgr.get_friend_code(qq_number)
        if friend_code is None:
            yield event.plain_result("你还未绑定你的账号！")
            return
        
        full_message = event.message_str
        parts = full_message.split()

        if len(parts) >= 2:
            option_index = next((index for index, part in enumerate(parts[1:], start=1) if part.startswith("-")), None)
            if option_index is None:
                param = " ".join(parts[1:])
                option = None
            else:
                param = " ".join(parts[1:option_index])
                option = parts[option_index].lower()
                if option_index == 1 or option not in ("-noconst", "-nolevel") or len(parts) > option_index + 1:
                    yield event.plain_result("指令格式错误，正确格式：/list [难度/定数/版本/ult] (-noconst/-nolevel)")
                    return
            if not param:
                yield event.plain_result("指令格式错误，正确格式：/list [难度/定数/版本/ult] (-noconst/-nolevel)")
                return
            no_const = option == "-noconst"
            no_level = option == "-nolevel"

            song_list = await self.res_mgr.get_list(
                param, qq_number, no_const=no_const, no_level=no_level
            )
            error_message = self._get_query_error_message(song_list)
            if error_message:
                yield event.plain_result(error_message)
                return
            if song_list is None or song_list == {}:
                yield event.plain_result("未找到符合条件的歌曲，请检查输入的难度、定数或版本是否正确。")
                return

            player = await self.res_mgr.get_player(friend_code)
            if player is None:
                yield event.plain_result("没有查询到账号数据，请确认已绑定 QQ 且落雪账号已同步中二节奏成绩。")
                return

            # 调用create_dsb生成图片
            image_path = await self.img_gen.create_list_image(data=song_list, player_name=player.get("name", "CHUNITHM"), rating_possession=player.get("rating_possession", "normal"))
            
            # 检查图片是否生成成功
            if image_path and os.path.exists(image_path):
                # 返回图片
                yield self._quoted_image_result(event, image_path)
                
                # 清理临时文件
                self.res_mgr.cleanup_old_files()
            else:
                yield event.plain_result("图片生成失败")
        else:
            yield event.plain_result("指令格式错误，正确格式：/list [难度/定数/版本/ult]")

    @filter.command("s_refresh")
    async def cmd_refresh(self, event: AstrMessageEvent):
        '''手动刷新数据（管理员用）'''
        # 检查是否是管理员
        if not event.is_admin():
            yield event.plain_result("抱歉，只有管理员才能使用此命令。")
            return
        else:
            status = await self.res_mgr.fetch_from_api()
            if status == 'failed':
                yield event.plain_result("曲库刷新失败，已保留原有数据，请稍后重试。")
                return
            message = f"曲库刷新完成，共 {len(self.res_mgr.songs)} 首歌曲。"
            if status == 'songs_only':
                message += "别名刷新失败，已保留已有别名。"
            yield event.plain_result(message)

            self.res_mgr.load_config()
            logger.info(f"导入config成功！")


# AstrBot 的旧版发现路径只识别 Main 或 *Plugin；复用同一类，不重复注册。
Main = ChunithmBot
