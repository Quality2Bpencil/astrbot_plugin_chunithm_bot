import os
import asyncio
import random
import string
import re
from collections import OrderedDict
from functools import lru_cache
from datetime import date
from PIL import Image, ImageColor, ImageDraw, ImageFilter, ImageFont, ImageOps
from pathlib import Path
import math
import time
from astrbot.api import logger
import unicodedata

from .resource_manager import ResourceManager

class ImageGenerator:
    SONG_GENRE_NAMES = {
        'POPS & ANIME': '流行 & 动漫',
        'niconico': 'niconico',
        '東方Project': '东方Project',
        'VARIETY': '其他游戏',
        'イロドリミドリ': '彩绿',
        'ゲキマイ': '音击舞萌',
        'ORIGINAL': '原创',
    }

    RATING_PALETTES = {
        'normal': [(255, 255, 255), (255, 255, 255)],
        'green': [(30, 155, 90), (65, 205, 115)],
        'orange': [(220, 120, 25), (255, 175, 60)],
        'red': [(200, 45, 65), (245, 95, 100)],
        'purple': [(130, 65, 205), (185, 110, 240)],
        'copper': [(153, 85, 49), (218, 158, 111), (162, 95, 57)],
        'silver': [(115, 130, 148), (206, 215, 225), (125, 141, 160)],
        'gold': [(212, 175, 54), (239, 207, 65), (255, 246, 101)],
        'platina': [(255, 213, 124), (255, 223, 165), (255, 249, 175)],
        'blue': [(92, 186, 211), (109, 201, 229), (109, 213, 255)],
        'rainbow_light': [(238, 194, 247), (250, 178, 228), (149, 132, 236), (119, 218, 211)],
        'rainbow': [(166, 119, 234), (243, 124, 173), (245, 175, 117), (233, 222, 108), (83, 206, 209)],
    }

    def __init__(self, plugin_name: str, resource_manager, data_root: Path):
        """
        初始化图片生成器
        
        Args:
            resource_manager: ResourceManager 实例，用于管理资源文件
        """
        self.res_mgr = resource_manager
        self.plugins_dir = data_root / "plugin_data" / plugin_name
        self.plugins_dir.mkdir(parents=True, exist_ok=True)
        self.temp_dir = self.plugins_dir / "temp_images"
        self.temp_dir.mkdir(exist_ok=True)
        self.jackets_dir = self.plugins_dir / "jackets"
        self.jackets_dir.mkdir(exist_ok=True)
        self.bgs_dir = self.plugins_dir / "bgs"
        self.bgs_dir.mkdir(exist_ok=True)
        self.fonts_dir = self.plugins_dir / "fonts"
        self.fonts_dir.mkdir(exist_ok=True)
        self._jacket_cache = OrderedDict()
        self._jacket_cache_bytes = 0
        self._jacket_cache_limit = 32 * 1024 * 1024
        self._render_semaphore = asyncio.Semaphore(2)

    def _render_jacket(self, jacket_path, size, radius, blur=6, opacity=110):
        """缓存处理后的曲绘；文件更新或绘制参数变化时重新生成。"""
        path = Path(jacket_path).resolve()
        stat = path.stat()
        key = (str(path), stat.st_mtime_ns, stat.st_size, size, radius, blur, opacity)
        cached = self._jacket_cache.get(key)
        if cached is not None:
            self._jacket_cache.move_to_end(key)
            return cached.copy()

        with Image.open(path) as source:
            jacket = source.convert('RGBA')
        jacket = jacket.resize((size * 2, size * 2), Image.Resampling.LANCZOS)
        rendered = self.add_rounded_corner_with_outer_blur(
            jacket, corner_radius=radius * 2, blur_radius=blur * 2,
            shadow_opacity=opacity,
        ).resize((size, size), Image.Resampling.LANCZOS)

        # 只缓存最终 RGBA 小图，按像素字节限制容量，淘汰最久未使用项。
        image_bytes = rendered.width * rendered.height * 4
        if image_bytes <= self._jacket_cache_limit:
            while self._jacket_cache_bytes + image_bytes > self._jacket_cache_limit:
                _, oldest = self._jacket_cache.popitem(last=False)
                self._jacket_cache_bytes -= oldest.width * oldest.height * 4
                oldest.close()
            self._jacket_cache[key] = rendered
            self._jacket_cache_bytes += image_bytes
            return rendered.copy()
        return rendered

    async def _render_jacket_async(self, jacket_path, size, radius, blur=6, opacity=110):
        """把 Pillow 曲绘处理移出事件循环，避免阻塞其他指令。"""
        async with self._render_semaphore:
            return await asyncio.to_thread(
                self._render_jacket, jacket_path, size, radius, blur, opacity
            )

    def save_compact_webp(self, image: Image.Image, output_path):
        """优先保存为 WebP 以减小体积；失败时回退到 PNG。"""
        path = Path(output_path)
        if path.suffix.lower() != '.webp':
            path = path.with_suffix('.webp')

        # 已确认不需要透明通道时，统一转 RGB 可稳定减小体积
        img = image if image.mode == 'RGB' else image.convert('RGB')

        try:
            img.save(path, 'WEBP', quality=90, method=6)
            return path
        except Exception:
            # WEBP 编码失败时，回退为 PNG 以保证可用性
            fallback_path = path.with_suffix('.png')
            img.save(fallback_path, 'PNG', optimize=True, compress_level=9)
            return fallback_path

    def draw_blurred_text(self, image, position, text, font, fill, blur_radius,
                           blur_color=None, blur_offset=(0, 0), stroke_width=0,
                           stroke_fill=None, anchor=None):
        """在图像上叠加一个高斯模糊的文字底层，再绘制清晰文字。"""
        if blur_radius <= 0:
            return image

        if len(fill) == 3:
            base_fill = (*fill, 255)
        else:
            base_fill = fill

        if blur_color is None:
            blur_fill = base_fill[:-1] + (180,)
        elif len(blur_color) == 3:
            blur_fill = (*blur_color, 180)
        else:
            blur_fill = blur_color

        blur_layer = Image.new('RGBA', image.size, (0, 0, 0, 0))
        blur_draw = ImageDraw.Draw(blur_layer)
        blur_position = (
            position[0] + blur_offset[0],
            position[1] + blur_offset[1]
        )
        blur_draw.text(
            blur_position,
            text,
            font=font,
            fill=blur_fill,
            stroke_width=stroke_width,
            stroke_fill=stroke_fill,
            anchor=anchor
        )
        blur_layer = blur_layer.filter(ImageFilter.GaussianBlur(radius=blur_radius))
        return Image.alpha_composite(image, blur_layer)
    
    def add_rounded_corner_with_outer_blur(self, image, corner_radius=50, blur_radius=10, shadow_opacity=180):
        """
        给图片添加圆角矩形，并在外围添加模糊效果
        
        Args:
            image: PIL Image对象 或 图片路径
            corner_radius: 圆角半径
            blur_radius: 模糊半径（像素）
        
        Returns:
            带外围模糊阴影的圆角图片
        """
        
        # 如果是路径，加载图片
        if isinstance(image, str):
            original = Image.open(image).convert("RGBA")
        else:
            original = image.convert("RGBA")
        
        # 计算新图像的尺寸（扩大以容纳外围模糊）
        blur_extension = blur_radius * 3  # 模糊效果的扩展区域
        new_width = original.width + blur_extension * 2
        new_height = original.height + blur_extension * 2
        
        # 创建新的透明背景图像
        result = Image.new('RGBA', (new_width, new_height), (0, 0, 0, 0))
        
        # 创建圆角矩形的蒙版
        mask = Image.new('L', (original.width, original.height), 0)
        draw = ImageDraw.Draw(mask)
        
        # 绘制白色圆角矩形作为蒙版
        draw.rounded_rectangle(
            [(0, 0), (original.width, original.height)],
            radius=corner_radius,
            fill=255
        )
        
        # 将原始图像应用圆角蒙版
        rounded_image = Image.new('RGBA', original.size, (0, 0, 0, 0))
        rounded_image.paste(original, (0, 0), mask)
        
        # 创建模糊背景层
        blur_layer = Image.new('RGBA', (new_width, new_height), (0, 0, 0, 0))
        blur_draw = ImageDraw.Draw(blur_layer)
        
        # 在模糊层上绘制圆角矩形（比原图稍大，用于产生模糊效果）
        blur_margin = blur_radius
        blur_draw.rounded_rectangle(
            [
                (blur_extension - blur_margin, blur_extension - blur_margin),
                (blur_extension + original.width + blur_margin, blur_extension + original.height + blur_margin)
            ],
            radius=corner_radius + blur_margin,
            fill=(255, 255, 255, shadow_opacity)
        )
        
        # 对模糊层应用高斯模糊
        blur_layer = blur_layer.filter(ImageFilter.GaussianBlur(radius=blur_radius))
        
        # 将模糊层粘贴到结果图像上
        result.paste(blur_layer, (0, 0), blur_layer)
        
        # 将圆角矩形图片粘贴到中央
        paste_x = blur_extension
        paste_y = blur_extension
        result.paste(rounded_image, (paste_x, paste_y), rounded_image)
        
        return result
    
    def paste_gradient_polygon(self, canvas, points, colors, angle_deg=135):
        # colors: [(r,g,b,a), ...] 至少2个
        min_x = min(x for x, y in points)
        max_x = max(x for x, y in points)
        min_y = min(y for x, y in points)
        max_y = max(y for x, y in points)

        width = max_x - min_x + 1
        height = max_y - min_y + 1

        gradient = Image.new('RGBA', (width, height), (0, 0, 0, 0))
        pixels = gradient.load()

        rad = math.radians(angle_deg)
        ux = math.cos(rad)
        uy = math.sin(rad)

        corners = [(0, 0), (width - 1, 0), (0, height - 1), (width - 1, height - 1)]
        proj_vals = [x * ux + y * uy for x, y in corners]
        proj_min = min(proj_vals)
        proj_max = max(proj_vals)
        denom = max(proj_max - proj_min, 1e-6)

        n = len(colors)
        seg_count = n - 1

        for y in range(height):
            for x in range(width):
                proj = x * ux + y * uy
                t = (proj - proj_min) / denom
                t = max(0.0, min(1.0, t))

                # 分段：0..1 映射到 0..seg_count
                pos = t * seg_count
                i = min(int(pos), seg_count - 1)
                local_t = pos - i

                c1 = colors[i]
                c2 = colors[i + 1]

                pixels[x, y] = (
                    int(c1[0] * (1 - local_t) + c2[0] * local_t),
                    int(c1[1] * (1 - local_t) + c2[1] * local_t),
                    int(c1[2] * (1 - local_t) + c2[2] * local_t),
                    int(c1[3] * (1 - local_t) + c2[3] * local_t),
                )

        mask = Image.new('L', (width, height), 0)
        mask_draw = ImageDraw.Draw(mask)
        local_points = [(x - min_x, y - min_y) for x, y in points]
        mask_draw.polygon(local_points, fill=255)

        canvas.paste(gradient, (min_x, min_y), mask)
    
    def draw_shadow_rounded_rect(self, base_img, xy, radius, fill,
                                    shadow_offset=(8, 8),
                                    shadow_color=(0, 0, 0, 120),
                                    blur_radius=12):
        """在 base_img 上绘制带阴影的圆角矩形。"""
        x1, y1, x2, y2 = xy
        shape_w = max(1, x2 - x1)
        shape_h = max(1, y2 - y1)

        margin = int(blur_radius * 3)
        left = max(0, min(x1, x1 + shadow_offset[0]) - margin)
        top = max(0, min(y1, y1 + shadow_offset[1]) - margin)
        right = min(base_img.width, max(x2, x2 + shadow_offset[0]) + margin)
        bottom = min(base_img.height, max(y2, y2 + shadow_offset[1]) + margin)
        region_size = (right - left, bottom - top)

        shadow_layer = Image.new('RGBA', region_size, (0, 0, 0, 0))
        shadow_draw = ImageDraw.Draw(shadow_layer)
        sx = x1 + shadow_offset[0] - left
        sy = y1 + shadow_offset[1] - top
        shadow_draw.rounded_rectangle(
            (sx, sy, sx + shape_w, sy + shape_h),
            radius=radius,
            fill=shadow_color
        )
        shadow_layer = shadow_layer.filter(ImageFilter.GaussianBlur(radius=blur_radius))

        shape_layer = Image.new('RGBA', region_size, (0, 0, 0, 0))
        shape_draw = ImageDraw.Draw(shape_layer)
        shape_draw.rounded_rectangle((x1 - left, y1 - top, x2 - left, y2 - top), radius=radius, fill=fill)

        region = base_img.crop((left, top, right, bottom))
        region = Image.alpha_composite(region, shadow_layer)
        region = Image.alpha_composite(region, shape_layer)
        base_img.paste(region, (left, top))
        return base_img

    def draw_shadow_gradient_rounded_rect(
        self,
        base_img,
        xy,                          # (x1, y1, x2, y2)
        radius=30,
        top_color=(165, 89, 255, 255),   # 上半颜色
        bottom_color=(255, 255, 255, 255), # 下半颜色
        transition_center=0.5,       # 过渡中心，0~1
        transition_width=0.22,       # 过渡带宽度，0~1，越大越柔和
        shadow_offset=(6, 6),
        shadow_color=(0, 0, 0, 120),
        shadow_blur=12
    ):
        if base_img.mode != "RGBA":
            base_img = base_img.convert("RGBA")

        x1, y1, x2, y2 = xy
        w = max(1, x2 - x1)
        h = max(1, y2 - y1)

        # Limit shadow work to the card bounds and the blur's visible extent.
        margin = int(shadow_blur * 3)
        sx1 = x1 + shadow_offset[0]
        sy1 = y1 + shadow_offset[1]
        sx2 = x2 + shadow_offset[0]
        sy2 = y2 + shadow_offset[1]
        left = max(0, min(x1, sx1) - margin)
        top = max(0, min(y1, sy1) - margin)
        right = min(base_img.width, max(x2, sx2) + margin)
        bottom = min(base_img.height, max(y2, sy2) + margin)
        region_size = (right - left, bottom - top)

        # 1) 阴影层
        shadow_layer = Image.new("RGBA", region_size, (0, 0, 0, 0))
        sd = ImageDraw.Draw(shadow_layer)
        sd.rounded_rectangle(
            (sx1 - left, sy1 - top, sx2 - left, sy2 - top),
            radius=radius,
            fill=shadow_color
        )
        shadow_layer = shadow_layer.filter(ImageFilter.GaussianBlur(shadow_blur))

        # 2) 渐变填充层（先做矩形渐变）
        grad = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        grad_draw = ImageDraw.Draw(grad)

        c = max(0.0, min(1.0, transition_center))
        tw = max(0.001, min(1.0, transition_width))
        t0 = max(0.0, c - tw / 2.0)
        t1 = min(1.0, c + tw / 2.0)

        for yy in range(h):
            t = yy / max(h - 1, 1)

            # 上半固定颜色 -> 中间平滑过渡 -> 下半固定颜色
            if t <= t0:
                k = 0.0
            elif t >= t1:
                k = 1.0
            else:
                u = (t - t0) / (t1 - t0)
                # smoothstep，让过渡更自然
                k = u * u * (3 - 2 * u)

            color = (
                int(top_color[0] * (1 - k) + bottom_color[0] * k),
                int(top_color[1] * (1 - k) + bottom_color[1] * k),
                int(top_color[2] * (1 - k) + bottom_color[2] * k),
                int(top_color[3] * (1 - k) + bottom_color[3] * k),
            )
            grad_draw.line((0, yy, w - 1, yy), fill=color)

        # 3) 圆角蒙版裁切
        mask = Image.new("L", (w, h), 0)
        md = ImageDraw.Draw(mask)
        md.rounded_rectangle((0, 0, w, h), radius=radius, fill=255)

        shape_layer = Image.new("RGBA", region_size, (0, 0, 0, 0))
        shape_layer.paste(grad, (x1 - left, y1 - top), mask)

        # 合成：底图 + 阴影 + 形状
        region = base_img.crop((left, top, right, bottom)).convert("RGBA")
        region = Image.alpha_composite(region, shadow_layer)
        region = Image.alpha_composite(region, shape_layer)
        base_img.paste(region, (left, top))
        return base_img

    def draw_shadow_parallelogram(self, base_img, points, fill,
                                    shadow_offset=(8, 8),
                                    shadow_color=(0, 0, 0, 140),
                                    blur_radius=12):
        """在 base_img 上绘制带阴影的平行四边形。"""
        if base_img.mode != 'RGBA':
            base_img = base_img.convert('RGBA')

        shadow_points = [
            (px + shadow_offset[0], py + shadow_offset[1])
            for px, py in points
        ]

        margin = int(blur_radius * 3)
        left = max(0, min(min(x for x, _ in points), min(x for x, _ in shadow_points)) - margin)
        top = max(0, min(min(y for _, y in points), min(y for _, y in shadow_points)) - margin)
        right = min(base_img.width, max(max(x for x, _ in points), max(x for x, _ in shadow_points)) + margin + 1)
        bottom = min(base_img.height, max(max(y for _, y in points), max(y for _, y in shadow_points)) + margin + 1)
        region_size = (right - left, bottom - top)

        shadow_layer = Image.new('RGBA', region_size, (0, 0, 0, 0))
        shadow_draw = ImageDraw.Draw(shadow_layer)
        shadow_draw.polygon([(x - left, y - top) for x, y in shadow_points], fill=shadow_color)
        shadow_layer = shadow_layer.filter(ImageFilter.GaussianBlur(radius=blur_radius))

        shape_layer = Image.new('RGBA', region_size, (0, 0, 0, 0))
        shape_draw = ImageDraw.Draw(shape_layer)
        shape_draw.polygon([(x - left, y - top) for x, y in points], fill=fill)

        region = base_img.crop((left, top, right, bottom))
        region = Image.alpha_composite(region, shadow_layer)
        region = Image.alpha_composite(region, shape_layer)
        base_img.paste(region, (left, top))
        return base_img
    
    def truncate_text_to_fit(self, draw, text, font, max_width, ellipsis="..."):
        """
        根据最大宽度截断文本，添加省略号
        """
        # 如果完整文本已经适合，直接返回
        if draw.textlength(text, font=font) <= max_width:
            return text
        
        # 逐字符尝试，找到合适的截断点
        for i in range(len(text), 0, -1):
            # 截取前 i 个字符 + 省略号
            truncated = text[:i] + ellipsis
            width = draw.textlength(truncated, font=font)
            
            if width <= max_width:
                return truncated
        
        # 极端情况：连一个字符都放不下
        return ellipsis
    
    @staticmethod
    @lru_cache(maxsize=4096)
    def _title_has_glyph(font, char):
        # Pillow 不自动字体回退；将字形与未分配码位的缺字框比较。
        glyph = font.getmask(char)
        missing = font.getmask(chr(0x10FFFF))
        return (glyph.size, bytes(glyph)) != (missing.size, bytes(missing))

    @staticmethod
    @lru_cache(maxsize=16)
    def _title_fallback_font(path, size):
        font = ImageFont.truetype(path, size)
        try:
            font.set_variation_by_name('Bold')
        except (ValueError, OSError):
            pass  # 非可变字体直接使用其原字重。
        return font

    def _title_runs(self, text, font):
        """保留正常字符的原字体，仅为缺字选择备用字体。"""
        runs = []
        for char in text:
            selected = font
            if not self._title_has_glyph(font, char):
                for name in ('NotoSansJP-VF.ttf', 'SourceHanSans.ttc', 'LXGWWenKai-Medium.ttf'):
                    path = self.fonts_dir / name
                    if not path.is_file():
                        continue
                    fallback = self._title_fallback_font(str(path), font.size)
                    if self._title_has_glyph(fallback, char):
                        selected = fallback
                        break
            if runs and runs[-1][1] is selected:
                runs[-1] = (runs[-1][0] + char, selected)
            else:
                runs.append((char, selected))
        return runs

    def _title_width(self, text, font):
        x, right = 0.0, 0.0
        for run, run_font in self._title_runs(text, font):
            right = max(right, x + run_font.getbbox(run, anchor='ls')[2])
            x += run_font.getlength(run)
        return max(x, right)

    def _truncate_title(self, text, font, max_width):
        if self._title_width(text, font) <= max_width:
            return text
        for length in range(len(text) - 1, -1, -1):
            candidate = text[:length] + '...'
            if self._title_width(candidate, font) <= max_width:
                return candidate
        return ''

    @staticmethod
    def _rights_paragraphs(rights):
        """按文本结构分段，不枚举版权方或署名标签，不猜测任意语义。"""
        paragraphs = []
        # 全角空格、制表符和连续空格视作显式分隔符。
        for line in re.split(r'\r?\n|[\u3000\t]+| {2,}', rights.strip()):
            # 仅在独立版权标记及单词版权方后识别“大写标签:内容”。
            # 如 ©AUTOMUSS CHARACTER DESIGN:...，不拆 © Muv-Luv: The Answer。
            line = re.sub(
                r'((?:©|℗|\([CP]\))\s*[^\s:：]+)[ ]+'
                r'(?=[A-Z][A-Z_-]*(?:[ ]+[A-Z][A-Z_-]*){0,3}[ ]*[:：])',
                r'\1\n', line,
            )
            paragraphs.extend(part.strip() for part in line.splitlines() if part.strip())
        return paragraphs

    @staticmethod
    def _wrap_rights(draw, paragraph, font, max_width):
        """英文按单词折行，其余文字按字符；超长单词才拆分。"""
        tokens = re.findall(r"[A-Za-z0-9]+(?:[’'._/-][A-Za-z0-9]+)*|[^A-Za-z0-9]", paragraph)
        lines, line = [], ''
        for token in tokens:
            if line and draw.textlength(line + token, font=font) > max_width:
                lines.append(line.rstrip())
                line = ''
            if not line and token.isspace():
                continue
            if draw.textlength(token, font=font) > max_width:
                for char in token:
                    if line and draw.textlength(line + char, font=font) > max_width:
                        lines.append(line)
                        line = ''
                    line += char
            else:
                line += token
        if line:
            lines.append(line.rstrip())
        return lines

    def _draw_title(self, draw, position, text, font, fill='black'):
        # 原 draw.text 默认以左侧 ascender 为锚点，换算为主字体基线后统一绘制。
        x, y = position
        baseline = y + font.getmetrics()[0]
        for run, run_font in self._title_runs(text, font):
            draw.text((x, baseline), run, font=run_font, fill=fill, anchor='ls')
            x += run_font.getlength(run)

    async def create_dsb_image(self, data, output_path=None):
        """
        生成定数表图片
        """
        background_path = self.bgs_dir / 'general_bg.png'

        # 画布尺寸
        canvas_width = 1600
        canvas_height = 85

        for const, songs in data.items():
            row_num = (len(songs) + 7) // 8
            canvas_height += 120 + row_num * 183 + 40

        # 加载背景图片
        if background_path and os.path.exists(background_path):
            # 加载背景图片并调整到画布大小
            background = Image.open(background_path).convert('RGBA')
            background = background.resize((canvas_width, canvas_height), Image.Resampling.LANCZOS)
            canvas = background.copy()
        else:
            # 没有背景图片，使用纯色背景
            canvas = Image.new('RGB', (canvas_width, canvas_height), (20, 20, 30))

        # 确保后续 alpha 合成稳定
        canvas = canvas.convert('RGBA')

        # 定数框参数
        frame_base = 250
        frame_height = 75
        frame_tan_a = 3

        # 圆角矩形底
        col_num = 8
        bg_x0, bg_y0 = 81, 120
        bg_width = 157
        bg_height = 157
        bg_spacing_x = 183
        bg_spacing_y = 183
        rect_specs = []

        top_y = 70
        
        for const, songs in data.items():
            # 在中间画一个平行四边形（定数框）
            p1_x, p1_y = 688, top_y
            p2_x, p2_y = p1_x + frame_base, p1_y
            p3_x, p3_y = round(p2_x - frame_height / frame_tan_a), p2_y + frame_height
            p4_x, p4_y = p3_x - frame_base, p3_y

            parallelogram_points = [
                (p1_x, p1_y),
                (p2_x, p2_y),
                (p3_x, p3_y),
                (p4_x, p4_y),
            ]
            canvas = self.draw_shadow_parallelogram(
                canvas,
                points=parallelogram_points,
                fill=(255, 255, 255, 235),
                shadow_offset=(3, 3),
                shadow_color=(15, 25, 70, 130),
                blur_radius=10,
            )

            # 圆角矩形底
            index = 0
            for song in songs:
                await asyncio.sleep(0)
                level_index = song.get('level_index', -1)
                x1 = bg_x0 + (index % col_num) * bg_spacing_x
                y1 = top_y + bg_y0 + (index // col_num) * bg_spacing_y
                x2 = x1 + bg_width
                y2 = y1 + bg_height

                # 背景颜色
                color = (255, 255, 255, 255) # 默认为白色
                if level_index == 4: 
                    color = (30, 30, 30, 255) # 灰色
                elif level_index == 3:
                    color = (165, 89, 255, 255) # 紫色
                elif level_index == 2:
                    color = (255, 0, 0, 255) # 红色
                elif level_index == 1:
                    color = (255, 192, 0, 255) # 橙色
                elif level_index == 0:
                    color = (0, 176, 80, 255) # 绿色

                rect_specs.append(
                    {
                        'xy': (x1, y1, x2, y2),
                        'radius': 31,
                        'top_color': color,
                        'bottom_color': (255, 255, 255, 255),
                        'transition_center': 0.65,
                        'transition_width': 0.28,
                        'shadow_offset': (3, 3),
                        'shadow_color': (15, 25, 70, 130),
                        'shadow_blur': 10,
                    }
                )
                index += 1

            row_num = (len(songs) + col_num - 1) // col_num
            top_y += bg_y0 + row_num * bg_spacing_y + 40

        for spec in rect_specs:
            canvas = self.draw_shadow_gradient_rounded_rect(canvas, **spec)    

        const_font = ImageFont.truetype(self.fonts_dir / 'OPPO Sans 4.0.ttf', 52)
        const_font.set_variation_by_name('Bold')

        text_data = []
        draw = ImageDraw.Draw(canvas, 'RGBA')
        
        small_base = 16
        jacket_size = 170
        jacket_radius = 26
        
        top_y = 70

        for const, songs in data.items():
            p1_x, p1_y = 688, top_y
            p2_x, p2_y = p1_x + frame_base, p1_y
            p3_x, p3_y = round(p2_x - frame_height / frame_tan_a), p2_y + frame_height
            p4_x, p4_y = p3_x - frame_base, p3_y

            # 左侧的绿色平行四边形
            parallelogram_points = [
                (p1_x, p1_y),
                (p1_x + small_base, p2_y),
                (p4_x + small_base, p3_y),
                (p4_x, p4_y),
            ]
            draw.polygon(
                parallelogram_points,
                fill=(0, 204, 107, 255) # 绿色
            )
            
            # 右侧的紫色平行四边形
            parallelogram_points = [
                (p2_x - small_base, p1_y),
                (p2_x, p2_y),
                (p3_x, p3_y),
                (p3_x - small_base, p4_y),
            ]
            draw.polygon(
                parallelogram_points,
                fill=(165, 89, 255, 255) # 紫色
            )

            const_x = canvas_width // 2
            const_y = top_y + 38

            text_data.append({
                'position': (const_x, const_y),
                'text': f'{const:.1f}',
                'color': (0, 0, 0, 255),
                'font': const_font,
                'anchor': 'mm'
            })

            # 每首歌
            index = 0
            for song in songs:
                # ========== 曲绘部分 ==========
                song_id = song.get('id', 2353) # 其实2353是幻想即兴曲（
                jacket_path = await self.res_mgr.get_jacket(song_id)
                level_index = song.get('level_index', -1)

                jacket_x = bg_x0 + (index % col_num) * bg_spacing_x + 12
                jacket_y = top_y + bg_y0 + (index // col_num) * bg_spacing_y + 12

                try:
                    jacket_with_shadow = await self._render_jacket_async(
                        jacket_path, jacket_size, jacket_radius
                    )

                    # 计算偏移（因为有扩展区域）
                    blur_extension = 6 * 3  # blur_radius * 3
                    canvas.paste(
                        jacket_with_shadow,
                        (jacket_x - blur_extension, jacket_y - blur_extension),
                        jacket_with_shadow
                    )

                except Exception as e:
                    # 如果加载失败，画一个灰色矩形
                    fallback = Image.new('RGBA', (jacket_size, jacket_size), (200, 200, 200))
                    canvas.paste(fallback, (jacket_x - 5, jacket_y - 5), fallback)
                    
                    # 添加文字
                    text_img = Image.new('RGBA', (jacket_size, jacket_size), (0, 0, 0, 0))
                    text_draw = ImageDraw.Draw(text_img)
                    text_draw.text((jacket_size//2 - 40, jacket_size//2 - 10), 
                                "No Image", fill=(100, 100, 100))
                    canvas.paste(text_img, (jacket_x, jacket_y), text_img)
                
                index += 1
            
            row_num = (len(songs) + col_num - 1) // col_num
            top_y += bg_y0 + row_num * bg_spacing_y + 40

        # 添加文字
        for item in text_data:
            draw.text(item['position'], item['text'], 
                    fill=item['color'], font=item['font'],
                    anchor=item.get('anchor'))
        
        # 保存图片
        if output_path is None:
            random_name = ''.join(random.choices(string.ascii_letters + string.digits, k=8))
            output_path = self.temp_dir / f"dsb_{random_name}.webp"
        
        output_path = await asyncio.to_thread(self.save_compact_webp, canvas, output_path)
        return str(output_path)

    async def create_song_info_image(self, song_data, output_path=None):
        """使用通用背景动态绘制曲目信息，兼容四谱和 ULTIMA 五谱布局。"""
        background_path = self.bgs_dir / 'verse_bg.png'
        if background_path.exists():
            with Image.open(background_path) as background:
                canvas = background.convert('RGBA').resize(
                    (1600, 1200), Image.Resampling.LANCZOS
                )
        else:
            canvas = Image.new('RGBA', (1600, 1200), (20, 20, 30, 255))

        # 模板的边框、标题和标签都由代码生成，不再依赖两张预制底图。
        purple = (165, 89, 255, 255)
        canvas = self.draw_shadow_rounded_rect(
            canvas, (80, 207, 1520, 1130), 104, purple,
            shadow_offset=(0, 0), shadow_color=(15, 25, 30, 160), blur_radius=10,
        )
        draw = ImageDraw.Draw(canvas)
        draw.rounded_rectangle((93, 220, 1507, 1117), radius=91, fill='white')
        canvas = self.draw_shadow_parallelogram(
            canvas, [(636, 56), (990, 56), (966, 137), (612, 137)],
            fill='white', shadow_offset=(0, 0),
            shadow_color=(15, 25, 30, 150), blur_radius=6,
        )
        draw = ImageDraw.Draw(canvas)
        draw.polygon([(636, 56), (649, 56), (625, 137), (612, 137)], fill=(0, 230, 107))
        draw.polygon([(977, 56), (990, 56), (966, 137), (953, 137)], fill=purple)

        def oppo(size, weight):
            font = ImageFont.truetype(self.fonts_dir / 'OPPO Sans 4.0.ttf', size)
            font.set_variation_by_name(weight)
            return font

        draw.text((800, 97), '曲目信息', font=oppo(46, 'SemiBold'), fill='black', anchor='mm')
        disabled = song_data.get('disabled') is True
        if disabled:
            canvas = self.draw_shadow_parallelogram(
                canvas, [(1250, 68), (1480, 68), (1460, 133), (1230, 133)],
                fill=(255, 245, 245, 255), shadow_offset=(2, 3),
                shadow_color=(80, 25, 35, 120), blur_radius=6,
            )
            draw = ImageDraw.Draw(canvas)
            draw.polygon([(1250, 68), (1262, 68), (1242, 133), (1230, 133)],
                         fill=(190, 45, 55))
            draw.polygon([(1468, 68), (1480, 68), (1460, 133), (1448, 133)],
                         fill=(190, 45, 55))
            draw.text((1355, 100), '已删除', font=oppo(34, 'SemiBold'),
                      fill=(175, 35, 45), anchor='mm')

        # 使用曲目级首次配信日期，避免误用新增 ULTIMA 的配信日期。
        release_date = song_data.get('release_date')
        if 'release_date' not in song_data:
            release_text = '国服配信日期：未知'
        elif release_date is None or (isinstance(release_date, str) and not release_date.strip()):
            release_text = '国服未上线'
        else:
            try:
                if not isinstance(release_date, str) or len(release_date) != 10:
                    raise ValueError('Invalid release date')
                release_date = date.fromisoformat(release_date).isoformat()
            except ValueError:
                release_date = '未知'
            release_text = f'国服配信日期：{release_date}'
        draw.text((1430, 1050), release_text,
                  font=oppo(32, 'Medium'), fill=(55, 55, 65), anchor='rt')

        rights = song_data.get('rights')
        if isinstance(rights, str) and rights.strip():
            # 右下角空白区，保留原换行；过长时缩小字号，避免进入谱师区域。
            for size in range(24, 7, -1):
                rights_font = ImageFont.truetype(self.fonts_dir / 'NotoSansJP-VF.ttf', size)
                rights_font.set_variation_by_name('Medium')
                lines = []
                for paragraph in self._rights_paragraphs(rights):
                    lines.extend(self._wrap_rights(draw, paragraph, rights_font, 635))
                text = '\n'.join(lines)
                bounds = draw.multiline_textbbox((0, 0), text, font=rights_font, spacing=5)
                if bounds[3] - bounds[1] <= 130:
                    break
            draw.multiline_text(
                (1430 - bounds[2], 1032 - bounds[3]), text,
                font=rights_font, fill=(70, 70, 80), spacing=5, align='right',
            )

        label_font = oppo(25, 'Regular')
        for x, label in [(410, 'ID'), (592, 'BPM'), (784, '分类'), (1007, '所属版本')]:
            draw.polygon([(x - 11, 406), (x - 5, 406), (x - 12, 429), (x - 18, 429)], fill='black')
            draw.text((x, 409), label, font=label_font, fill='black', anchor='lt')

        jacket_path = await self.res_mgr.get_jacket(song_data.get('id', 2353))
        # ========== 曲绘部分 ==========
        jacket_size = 250
        jacket_radius = 50
        jacket_x = 145
        jacket_y = 257
        
        try:
            jacket_with_shadow = await self._render_jacket_async(
                jacket_path, jacket_size, jacket_radius, blur=5, opacity=180
            )
            if disabled:
                alpha = jacket_with_shadow.getchannel('A')
                jacket_with_shadow = ImageOps.grayscale(jacket_with_shadow).convert('RGBA')
                jacket_with_shadow.putalpha(alpha)

            # 计算偏移（因为有扩展区域）
            blur_extension = 5 * 3  # blur_radius * 3
            canvas.paste(
                jacket_with_shadow,
                (jacket_x - blur_extension, jacket_y - blur_extension),
                jacket_with_shadow
            )

        except Exception as e:
            # 如果加载失败，画一个灰色矩形
            fallback = Image.new('RGBA', (jacket_size, jacket_size), (200, 200, 200))
            canvas.paste(fallback, (jacket_x - 5, jacket_y - 5), fallback)
            
            # 添加文字
            text_img = Image.new('RGBA', (jacket_size, jacket_size), (0, 0, 0, 0))
            text_draw = ImageDraw.Draw(text_img)
            text_draw.text((jacket_size//2 - 40, jacket_size//2 - 10), 
                        "No Image", fill=(100, 100, 100))
            canvas.paste(text_img, (jacket_x, jacket_y), text_img)

        title_font = ImageFont.truetype(self.fonts_dir / 'LINESeedJP_TTF_Bd.ttf', 70)
        artist_font = ImageFont.truetype(self.fonts_dir / 'LXGWWenKai-Medium.ttf', 38)
        info_font = oppo(36, 'Medium')
        num_font = oppo(45, 'SemiBold')
        row_font = oppo(28, 'Medium')
        nd_font = ImageFont.truetype(self.fonts_dir / 'LINESeedJP_TTF_Bd.ttf', 34)
        title = self._truncate_title(song_data.get('title', '未知'), title_font, 1050)
        artist = self.truncate_text_to_fit(draw, song_data.get('artist', '未知'), artist_font, 1050)
        self._draw_title(draw, (390, 237), title, title_font)
        draw.text((390, 339), artist, font=artist_font, fill='black')
        genre = song_data.get('genre') or '未知'
        genre = self.SONG_GENRE_NAMES.get(genre.strip(), genre)
        for x, value in [
            (410, song_data.get('id', '未知')),
            (592, song_data.get('bpm', '未知')),
            (784, genre),
            (1007, self.res_mgr.version_map.get(song_data.get('version', 0), '未知')),
        ]:
            draw.text((x, 435), str(value), font=info_font, fill='black')

        difficulties = song_data['difficulties']
        has_ultima = len(difficulties) >= 5
        # 保持原模板的数据坐标，两种布局共用一套绘制逻辑。
        rows = [
            ('BASIC', (0, 176, 80), 1037),
            ('ADVANCED', (255, 192, 0), 914),
            ('EXPERT', (255, 0, 0), 792),
            ('MASTER', purple, 668),
            ('ULTIMA', (0, 0, 0), 546),
        ]
        for index, (label, color, value_y) in enumerate(rows[:5 if has_ultima else 4]):
            if index >= len(difficulties):
                break
            if not has_ultima:
                value_y -= 72
            label_y = value_y - 35
            draw.polygon([(177, label_y - 1), (202, label_y - 1),
                          (177, label_y + 80), (152, label_y + 80)], fill=color)
            draw.text((207, label_y + 4), label, font=row_font, fill=color, anchor='lt')
            draw.text((500, label_y + 4), '物量', font=row_font, fill='black', anchor='lt')
            difficulty = difficulties[index]
            draw.text((203, value_y), f"{difficulty.get('level_value', 0):.1f}", font=num_font, fill='black')
            draw.text((500, value_y), str(difficulty.get('notes', {}).get('total', 0)), font=num_font, fill='black')
            if index >= 2:
                draw.text((795, label_y + 4), '谱师', font=row_font, fill='black', anchor='lt')
                designer = self.truncate_text_to_fit(
                    draw, difficulty.get('note_designer', '未知'), nd_font, 700
                )
                draw.text((795, value_y + 2), designer, font=nd_font, fill='black')

        if output_path is None:
            random_name = ''.join(random.choices(string.ascii_letters + string.digits, k=8))
            output_path = self.temp_dir / f"song_info_{random_name}.webp"
        return str(await asyncio.to_thread(self.save_compact_webp, canvas, output_path))

    def _rating_gradient(self, size, color_name):
        """领域色共享渲染；虹色使用二维渐变，保留参考图的上下色彩变化。"""
        colors = self.RATING_PALETTES.get(color_name, self.RATING_PALETTES['normal'])
        lower = {
            'rainbow': [(189, 126, 241), (244, 139, 166), (248, 191, 115), (207, 229, 134), (64, 210, 213)],
            'rainbow_light': [(240, 229, 252), (225, 242, 244), (159, 235, 207), (109, 232, 158)],
        }.get(color_name, colors)
        # 小尺寸色场插值放大，避免在最终尺寸逐像素计算。
        gradient = Image.new('RGB', (256, 64))
        pixels = gradient.load()
        for x in range(256):
            position = x / 255 * (len(colors) - 1)
            segment = min(int(position), len(colors) - 2)
            t = position - segment
            top = [a * (1 - t) + b * t for a, b in zip(colors[segment], colors[segment + 1])]
            bottom = [a * (1 - t) + b * t for a, b in zip(lower[segment], lower[segment + 1])]
            for y in range(64):
                v = y / 63
                pixels[x, y] = tuple(round(a * (1 - v) + b * v) for a, b in zip(top, bottom))
        return gradient.resize(size, Image.Resampling.BILINEAR).convert('RGBA')

    @staticmethod
    def _name_frame_color(rating_possession):
        # 当前 API 只有 rainbow（虹）；姓名牌显示浅虹。
        # 深虹调色板继续供数值 Rating 使用，未来领域枚举扩展时再接入。
        return 'rainbow_light' if rating_possession == 'rainbow' else rating_possession

    def _fill_name_frame(self, canvas, points, rating_possession):
        self._fill_palette_frame(canvas, points, self._name_frame_color(rating_possession))

    def _fill_palette_frame(self, canvas, points, color_name):
        """在已有阴影框上填充底色，普通领域为不透明纯白。"""
        left, top = min(x for x, y in points), min(y for x, y in points)
        width = max(x for x, y in points) - left + 1
        height = max(y for x, y in points) - top + 1
        gradient = self._rating_gradient((width, height), color_name)
        mask = Image.new('L', gradient.size)
        ImageDraw.Draw(mask).polygon([(x - left, y - top) for x, y in points], fill=255)
        canvas.paste(gradient, (left, top), mask)

    def _draw_rating_shadow(self, canvas, position, text, font, anchor):
        """标题与大小数字在所有底色上共用同一套轻阴影。"""
        return self.draw_blurred_text(
            canvas, position, text, font, fill=(255, 255, 255, 255),
            blur_radius=3,
            blur_color=(0, 0, 0, 100),
            stroke_width=0,
            blur_offset=(1, 1), anchor=anchor,
        )

    def _rating_bar_layout(self, title, value, label_x):
        """统一字号，并按可见文字宽度计算数字中心、分隔线和右边界。"""
        fonts = []
        for size in (46, 56, 40):
            font = ImageFont.truetype(self.fonts_dir / 'OPPO Sans 4.0.ttf', size)
            font.set_variation_by_name('Bold')
            fonts.append(font)
        digits = int(value * 10000 + 1e-10)
        large = f"{digits // 10000}.{digits // 100 % 100:02d}"
        small = f"{digits % 100:02d}"
        lb = fonts[1].getbbox(large, anchor='ls')
        sb = fonts[2].getbbox(small, anchor='ls')
        offset = fonts[1].getlength(large) + 3
        width = max(lb[2], offset + sb[2]) - min(lb[0], offset + sb[0])
        label_right = label_x + fonts[0].getlength(title)
        number_left = label_right + 32
        return number_left + width / 2, math.ceil(number_left + width + 40), round(label_right + 16)

    def _create_b30_background(self, rating_possession="normal", rating=0.0, best30_only=False, best30_title="Best 30"):
        """将横版背景逆时针旋转，动态绘制 B30/N20 模板。"""
        background_path = self.bgs_dir / 'verse_bg.png'
        if background_path.exists():
            with Image.open(background_path) as background:
                canvas = background.convert('RGBA')
                if not best30_only:
                    canvas = canvas.transpose(Image.Transpose.ROTATE_90)
                canvas = ImageOps.fit(
                    canvas, (1800, 1430 if best30_only else 2400),
                    method=Image.Resampling.LANCZOS, centering=(0.5, 0.5),
                )
        else:
            canvas = Image.new('RGBA', (1800, 1430 if best30_only else 2400), (20, 20, 30, 255))

        green = (0, 204, 107, 255)
        purple = (165, 89, 255, 255)

        def gradient_panel(points, color_name):
            nonlocal canvas
            canvas = self.draw_shadow_parallelogram(
                canvas, points, fill='white', shadow_offset=(2, 3), blur_radius=8,
            )
            self._fill_palette_frame(canvas, points, color_name)

        # 数值颜色与领域颜色独立；按展示精度消除浮点边界误差。
        rating_hundredths = int(rating * 100 + 1e-10)
        rating_color = 'rainbow'
        for upper, color in [(400, 'green'), (700, 'orange'), (1000, 'red'),
                             (1200, 'purple'), (1325, 'copper'), (1450, 'silver'),
                             (1525, 'gold'), (1600, 'platina'), (1700, 'rainbow_light')]:
            if rating_hundredths < upper:
                rating_color = color
                break
        top_title = best30_title if best30_only else 'Rating'
        _, rating_right, _ = self._rating_bar_layout(top_title, rating, 630)
        gradient_panel([(600, 137), (rating_right + 11, 137),
                        (rating_right - 11, 211), (578, 211)],
                       rating_color)
        gradient_panel([(86, 89), (620, 89), (583, 211), (50, 211)],
                       self._name_frame_color(rating_possession))
        draw = ImageDraw.Draw(canvas)
        draw.polygon([(86, 89), (104, 89), (68, 211), (50, 211)], fill=green)
        draw.polygon([(602, 89), (620, 89), (583, 211), (565, 211)], fill=purple)

        label_font = ImageFont.truetype(self.fonts_dir / 'OPPO Sans 4.0.ttf', 40)
        label_font.set_variation_by_name('Bold')
        rating_label_font = ImageFont.truetype(self.fonts_dir / 'OPPO Sans 4.0.ttf', 46)
        rating_label_font.set_variation_by_name('Bold')

        def label(position, text, font, anchor='lm'):
            nonlocal canvas, draw
            canvas = self._draw_rating_shadow(canvas, position, text, font, anchor)
            draw = ImageDraw.Draw(canvas)
            draw.text(position, text, font=font, fill='white', anchor=anchor)

        label((630, 178 if best30_only else 174), top_title, rating_label_font)
        for top, title, left_color, right_color in [
            (270, 'Best 30', green, purple),
            (1483, 'New 20', purple, green),
        ][:0 if best30_only else 2]:
            canvas = self.draw_shadow_parallelogram(
                canvas, [(688, top), (1115, top), (1097, top + 60), (670, top + 60)],
                fill=right_color, shadow_offset=(2, 3), blur_radius=7,
            )
            draw = ImageDraw.Draw(canvas)
            draw.polygon([(688, top), (880, top), (862, top + 60), (670, top + 60)], fill=left_color)
            draw.polygon([(878, top), (885, top), (867, top + 60), (860, top + 60)], fill='white')
            label((707, top + 31), title, label_font)

        # 与成绩数据使用相同的列距、行距和 New 20 偏移。
        for index in range(30 if best30_only else 50):
            x = 25 + (index % 5) * 353
            y = (277 if best30_only else 377) + (index // 5) * 182 + (123 if index >= 30 else 0)
            canvas = self.draw_shadow_rounded_rect(
                canvas, (x, y, x + 335, y + 137), radius=18, fill='white',
                shadow_offset=(2, 4), shadow_color=(20, 35, 40, 100), blur_radius=7,
            )
        return canvas

    @staticmethod
    def _rating_digits(rows, slots):
        # 单曲截到百分位，空位计零，平均值截到万分位。
        return sum(int(row['rating'] * 100 + 1e-10) for row in rows) * 100 // slots

    async def create_b30_image(self, songs_data, player_name="CHUNITHM", output_path=None, rating_possession="normal", best30_only=False, best30_title="Best 30"):
        """
        生成曲目信息图片（复用基础函数）
        """


        # 玩家昵称
        name_font = ImageFont.truetype(self.fonts_dir / 'LINESeedJP_TTF_Bd.ttf', 64)
        name_x = 334
        name_y = 153

        bests = list(self.res_mgr.valid_scores(songs_data.get('bests') or [], require_rating=True))[:30]
        new_bests = [] if best30_only else list(self.res_mgr.valid_scores(
            songs_data.get('new_bests') or [], require_rating=True))[:20]
        b30 = self._rating_digits(bests, 30)
        n20 = self._rating_digits(new_bests, 20)
        b50 = b30 if best30_only else self._rating_digits(bests + new_bests, 50)
        await self.res_mgr.prefetch_jackets(
            [row['id'] for row in bests + new_bests]
        )
        canvas = self._create_b30_background(rating_possession, b50 / 10000, best30_only, best30_title)
        
        jacket_size = 140
        jacket_radius = 15
        jacket_x0 = 40
        jacket_y0 = 394
        
        delta_x = 353
        delta_y = 182

        # 整组大小数字以实际墨迹边界居中，而非固定小数拼接点。
        def rating_parts(digits, center_x, baseline, large_size, small_size):
            large_text = f"{digits // 10000}.{digits // 100 % 100:02d}"
            small_text = f"{digits % 100:02d}"
            large_font = ImageFont.truetype(self.fonts_dir / 'OPPO Sans 4.0.ttf', large_size)
            small_font = ImageFont.truetype(self.fonts_dir / 'OPPO Sans 4.0.ttf', small_size)
            large_font.set_variation_by_name('Bold')
            small_font.set_variation_by_name('Bold')
            large_box = large_font.getbbox(large_text, anchor='ls')
            small_box = small_font.getbbox(small_text, anchor='ls')
            small_offset = large_font.getlength(large_text) + 3
            left = min(large_box[0], small_offset + small_box[0])
            right = max(large_box[2], small_offset + small_box[2])
            start = center_x - (left + right) / 2
            return [
                dict(text=large_text, position=(start, baseline), font=large_font, color='white', anchor='ls'),
                dict(text=small_text, position=(start + small_offset, baseline), font=small_font, color='white', anchor='ls'),
            ]

        text_data = [dict(
            text=unicodedata.normalize("NFKC", player_name), position=(name_x, name_y),
            font=name_font, color='black', anchor='mm',
        )]
        top_center = self._rating_bar_layout(best30_title if best30_only else 'Rating', b50 / 10000, 630)[0]
        numbers = (rating_parts(b50, top_center, 196, 56, 40)
                   + rating_parts(b30, 993, 319, 48, 38)
                   + rating_parts(n20, 993, 1532, 48, 38))
        if best30_only:
            numbers = numbers[:2]
        for item in numbers:
            canvas = self._draw_rating_shadow(
                canvas, item['position'], item['text'], item['font'], item['anchor'],
            )
        text_data.extend(numbers)

        # 创建绘图对象（使用RGBA模式支持透明度）
        draw = ImageDraw.Draw(canvas, 'RGBA')
        
        # 处理曲名
        title_font = ImageFont.truetype(self.fonts_dir / 'LINESeedJP_TTF_Bd.ttf', 24)
        title_x0 = 159
        title_y0 = 385

        # 处理分数
        score_font = ImageFont.truetype(self.fonts_dir / 'OPPO Sans 4.0.ttf', 39)
        score_font.set_variation_by_name('SemiBold')
        score_x0 = 162
        score_y0 = 443

        # 定数与Rating
        const_font = ImageFont.truetype(self.fonts_dir / 'OPPO Sans 4.0.ttf', 26)
        const_font.set_variation_by_name('SemiBold')
        const_x0 = 185
        const_y0 = 470

        # 角标
        leg_len1 = 25
        leg_len2 = 50

        # 难度标
        tan_a = 3
        width = 10
        height = 27
        p5_x0, p5_y0 = 170, 472
        p6_x0, p6_y0 = p5_x0 + width, p5_y0
        p7_x0, p7_y0 = round(p6_x0 - height / tan_a), p6_y0 + height
        p8_x0, p8_y0 = p7_x0 - width, p7_y0

        index = 0
        new_dy = -100 if best30_only else 0

        bests += [None] * (30 - len(bests))
        for song in bests + new_bests:
            await asyncio.sleep(0)
            # New 20 要再往下一点
            if index == 30:
                new_dy = 123

            if song is None:
                index += 1
                continue

            song_id = song.get('id', 2353) # 其实2353是幻想即兴曲（
            jacket_path = await self.res_mgr.get_jacket(song_id)
            level_index = song.get('level_index', -1)
            const = song['level_value']
            
            # ========== 曲绘部分 ==========
            jacket_x = jacket_x0 + (index % 5) * delta_x
            jacket_y = jacket_y0 + (index // 5) * delta_y + new_dy

            try:
                jacket_with_shadow = await self._render_jacket_async(
                    jacket_path, jacket_size, jacket_radius
                )

                # 计算偏移（因为有扩展区域）
                blur_extension = 6 * 3  # blur_radius * 3
                canvas.paste(
                    jacket_with_shadow,
                    (jacket_x - blur_extension, jacket_y - blur_extension),
                    jacket_with_shadow
                )

            except Exception as e:
                # 如果加载失败，画一个灰色矩形
                fallback = Image.new('RGBA', (jacket_size, jacket_size), (200, 200, 200))
                canvas.paste(fallback, (jacket_x - 5, jacket_y - 5), fallback)
                
                # 添加文字
                text_img = Image.new('RGBA', (jacket_size, jacket_size), (0, 0, 0, 0))
                text_draw = ImageDraw.Draw(text_img)
                text_draw.text((jacket_size//2 - 40, jacket_size//2 - 10), 
                            "No Image", fill=(100, 100, 100))
                canvas.paste(text_img, (jacket_x, jacket_y), text_img)

            # 文字部分
            title_text = self._truncate_title(song.get('song_name', 'Unknown Song'), title_font, 200)
            title_x = title_x0 + (index % 5) * delta_x
            title_y = title_y0 + (index // 5) * delta_y + new_dy

            score_x = score_x0 + (index % 5) * delta_x
            score_y = score_y0 + (index // 5) * delta_y + new_dy

            const_x = const_x0 + (index % 5) * delta_x
            const_y = const_y0 + (index // 5) * delta_y + new_dy

            text_data_extend = [
                {
                    # 曲名
                    'text': title_text,
                    'title_fallback': True,
                    'position': (title_x, title_y),
                    'font': title_font,
                    'color': 'black',
                },
                {
                    # 分数
                    'text': f"{song.get('score', 0):,}",
                    'position': (score_x, score_y),
                    'font': score_font,
                    'color': 'black',
                    'anchor': 'lm'
                },
                {
                    # 定数和Rating
                    'text': f"{const:.1f}   >  {int(song.get('rating', 0) * 100 + 1e-10) / 100:.2f}",
                    'position': (const_x, const_y),
                    'font': const_font,
                    'color': 'black',
                }
            ]

            text_data.extend(text_data_extend)

            # 难度标
            color = (255, 255, 255, 255) # 默认为白色
            if level_index == 4: 
                color = (0, 0, 0, 255) # 黑色
            elif level_index == 3:
                color = (165, 89, 255, 255) # 紫色
            elif level_index == 2:
                color = (255, 0, 0, 255) # 红色
            elif level_index == 1:
                color = (255, 192, 0, 255) # 橙色
            elif level_index == 0:
                color = (0, 176, 80, 255) # 绿色
            
            p5 = (p5_x0 + (index % 5) * delta_x, p5_y0 + (index // 5) * delta_y + new_dy)
            p6 = (p6_x0 + (index % 5) * delta_x, p6_y0 + (index // 5) * delta_y + new_dy)
            p7 = (p7_x0 + (index % 5) * delta_x, p7_y0 + (index // 5) * delta_y + new_dy)
            p8 = (p8_x0 + (index % 5) * delta_x, p8_y0 + (index // 5) * delta_y + new_dy)

            if color != (255, 255, 255, 255):
                # 绘制平行四边形
                draw.polygon(
                    [p5, p6, p7, p8],
                    fill=color # 填充颜色
                )

            # FC / AJ / AJC 标
            if song.get('full_combo') != None:
                # 添加右下角的等腰梯形缎带

                # 卡片与彩带共用精确边界，不再补偿旧位图模板的像素偏差。
                card_x = 25 + (index % 5) * delta_x
                card_y = 377 + (index // 5) * delta_y + new_dy
                right, bottom = card_x + 335, card_y + 137
                p1 = (right, bottom - leg_len2)
                p2 = (right, bottom - leg_len1)
                p3 = (right - leg_len1, bottom)
                p4 = (right - leg_len2, bottom)

                color = (255, 255, 255, 255) # 默认为白色
                if song['full_combo'] == 'fullcombo':
                    color = (86, 236, 24, 255) # 绿色
                elif song['full_combo'] == 'alljustice':
                    color = (251, 173, 29, 255) # 橙色
                elif song['full_combo'] == 'alljusticecritical':
                    self.paste_gradient_polygon(
                        canvas,
                        [p1, p2, p3, p4],
                        [
                            (255, 140, 140, 255),  # 柔和红
                            (255, 170, 150, 255),  # 橙红
                            (245, 180, 120, 255),  # 橙金
                            (230, 190, 110, 255),  # 暗橙黄
                            (200, 200, 130, 255),  # 黄绿
                            (160, 210, 180, 255),  # 蓝绿
                            (130, 200, 220, 255),  # 浅蓝
                            (100, 160, 210, 255),  # 中蓝
                            (80, 130, 200, 255),   # 深蓝
                        ],
                        angle_deg=135
                    )

                if color != (255, 255, 255, 255):
                    # 绘制梯形
                    draw.polygon(
                        [p1, p2, p3, p4],
                        fill=color # 填充颜色
                    )
            
            index += 1

        # 添加文字
        for item in text_data:
            if item.get('title_fallback'):
                self._draw_title(draw, item['position'], item['text'], item['font'], item['color'])
                continue
            draw.text(item['position'], item['text'], 
                    fill=item['color'], font=item['font'],
                    anchor=item.get('anchor'))
        
        # 保存图片
        if output_path is None:
            random_name = ''.join(random.choices(string.ascii_letters + string.digits, k=8))
            output_path = self.temp_dir / f"b30_{random_name}.webp"
        
        output_path = await asyncio.to_thread(self.save_compact_webp, canvas, output_path)
        return str(output_path)
    
    async def create_overpower_image(self, data, player_name="CHUNITHM", arg="level", output_path=None, rating_possession="normal"):
        background_path = self.bgs_dir / 'general_bg.png'

        # 画布尺寸
        line_num = len(data)
        bg_spacing = 230
        canvas_width = 1200
        canvas_height = 240 + line_num * bg_spacing

        # 加载背景图片
        if background_path and os.path.exists(background_path):
            # 加载背景图片并调整到画布大小
            background = Image.open(background_path).convert('RGBA')
            background = background.resize((canvas_width, canvas_height), Image.Resampling.LANCZOS)
            canvas = background.copy()
        else:
            # 没有背景图片，使用纯色背景
            canvas = Image.new('RGB', (canvas_width, canvas_height), (20, 20, 30))

        # 确保后续 alpha 合成稳定
        canvas = canvas.convert('RGBA')

        # 在顶部画一个平行四边形（ID框）
        frame_base = 400
        frame_height = 89
        frame_tan_a = 3
        p1_x, p1_y = 110, 60
        p2_x, p2_y = p1_x + frame_base, p1_y
        p3_x, p3_y = round(p2_x - frame_height / frame_tan_a), p2_y + frame_height
        p4_x, p4_y = p3_x - frame_base, p3_y

        parallelogram_points = [
            (p1_x, p1_y),
            (p2_x, p2_y),
            (p3_x, p3_y),
            (p4_x, p4_y),
        ]
        canvas = self.draw_shadow_parallelogram(
            canvas,
            points=parallelogram_points,
            fill=(255, 255, 255, 235),
            shadow_offset=(3, 3),
            shadow_color=(15, 25, 70, 130),
            blur_radius=10,
        )
        self._fill_name_frame(canvas, parallelogram_points, rating_possession)

        # 圆角矩形底
        bg_x0, bg_y0 = 90, 220
        bg_width = 1020
        bg_height = 175
        rect_specs = []

        # 进度条
        progress_bar_x0 = 60
        progress_bar_y0 = 100 # 进度条左上角的点在圆角矩形内的相对位置
        progress_bar_base = 915
        progress_bar_height = 45
        progress_bar_tan_a = 3
        parallelograms = []

        for index in range(len(data)):
            # 圆角矩形底
            rect_specs.append(
                {
                    'xy': (bg_x0, bg_y0 + index * bg_spacing, bg_x0 + bg_width, bg_y0 + bg_height + index * bg_spacing),
                    'radius': 34,
                    'fill': (255, 255, 255, 255),
                    'shadow_offset': (3, 3),
                    'shadow_color': (15, 25, 70, 130),
                    'blur_radius': 10,
                }
            )

            # 进度条
            p5_x, p5_y = bg_x0 + progress_bar_x0, bg_y0 + progress_bar_y0 + index * bg_spacing
            p6_x, p6_y = p5_x + progress_bar_base, p5_y
            p7_x, p7_y = round(p6_x - progress_bar_height / progress_bar_tan_a), p6_y + progress_bar_height
            p8_x, p8_y = p7_x - progress_bar_base, p7_y
            parallelogram_points = [
                (p5_x, p5_y),
                (p6_x, p6_y),
                (p7_x, p7_y),
                (p8_x, p8_y),
            ]
            parallelograms.append(
                {
                    'points': parallelogram_points,
                    'fill': (240, 240, 240, 255),
                    'shadow_offset': (3, 3),
                    'shadow_color': (15, 25, 70, 130),
                    'blur_radius': 7,
                }
            )

        for spec in rect_specs:
            canvas = self.draw_shadow_rounded_rect(canvas, **spec)    

        for parallelogram in parallelograms:
            canvas = self.draw_shadow_parallelogram(canvas, **parallelogram)

        # 玩家昵称
        name_font = ImageFont.truetype(self.fonts_dir / 'LINESeedJP_TTF_Bd.ttf', 48)
        name_x = 295
        name_y = 107

        text_data = [
            {
                # 昵称
                'text': unicodedata.normalize("NFKC", player_name), # 全角转半角
                'position': (name_x, name_y),
                'font': name_font,
                'color': 'black',
                'anchor': 'mm'
            },
        ]

        draw = ImageDraw.Draw(canvas, 'RGBA')

        small_base = 20

        # 左侧的绿色平行四边形
        parallelogram_points = [
            (p1_x, p1_y),
            (p1_x + small_base, p2_y),
            (p4_x + small_base, p3_y),
            (p4_x, p4_y),
        ]
        draw.polygon(
            parallelogram_points,
            fill=(0, 204, 107, 255) # 绿色
        )
        
        # 右侧的紫色平行四边形
        parallelogram_points = [
            (p2_x - small_base, p1_y),
            (p2_x, p2_y),
            (p3_x, p3_y),
            (p3_x - small_base, p4_y),
        ]
        draw.polygon(
            parallelogram_points,
            fill=(165, 89, 255, 255) # 紫色
        )

        level_sign_tan_a = 3
        if arg == "level":
            level_font = ImageFont.truetype(self.fonts_dir / 'OPPO Sans 4.0.ttf', 40)
            level_sign_x0 = 45
            level_sign_y0 = 30
            level_sign_base = 13
            level_sign_height = 40
        elif arg == "version":
            level_font = ImageFont.truetype(self.fonts_dir / 'OPPO Sans 4.0.ttf', 33)
            level_sign_x0 = 35
            level_sign_y0 = 35
            level_sign_base = 11
            level_sign_height = 34
        if arg == "genre":
            level_font = ImageFont.truetype(self.fonts_dir / 'OPPO Sans 4.0.ttf', 36)
            level_sign_x0 = 45
            level_sign_y0 = 30
            level_sign_base = 12
            level_sign_height = 37
        level_font.set_variation_by_name('SemiBold')

        if arg == "level" or arg == "genre":
            small_para_x0 = 160
        elif arg == "version":
            small_para_x0 = 165
        small_para_y0 = 26
        small_para_base = 7
        small_para_height = 21
        small_para_tan_a = 3
        small_para_spacing = 95
        small_para_color = [
            (0, 0, 0, 255), # 黑色
            (236, 48, 138, 255), # 玫红色
            (235, 155, 15, 255), # 橙色
            (70, 210, 20, 255), # 绿色
            (236, 48, 138, 255), # 玫红色
            (235, 155, 15, 255), # 橙色
            (0, 0, 0, 255), # 黑色
        ]

        small_texts = ["ALL", "AJC", "AJ", "FC", "SSS+", "SSS", "OVERPOWER"]
        small_text_font = ImageFont.truetype(self.fonts_dir / 'OPPO Sans 4.0.ttf', 22)
        small_texts_list = ["all", "ajc", "aj", "fc", "sssp", "sss"]

        num_font = ImageFont.truetype(self.fonts_dir / 'OPPO Sans 4.0.ttf', 30)
        num_font.set_variation_by_name('SemiBold')

        op_font = ImageFont.truetype(self.fonts_dir / 'OPPO Sans 4.0.ttf', 26)
        op_font.set_variation_by_name('SemiBold')

        # 进度条的进度
        progress_font = ImageFont.truetype(self.fonts_dir / 'OPPO Sans 4.0.ttf', 34)
        progress_font.set_variation_by_name('SemiBold')

        index = 0

        # 添加一些普通的平行四边形 以及 文字
        for key, value in data.items():
            # key 是 level，value 是 对应数据
            p9_x, p9_y = bg_x0 + level_sign_x0, bg_y0 + level_sign_y0 + index * bg_spacing
            p10_x, p10_y = p9_x + level_sign_base, p9_y
            p11_x, p11_y = round(p10_x - level_sign_height / level_sign_tan_a), p10_y + level_sign_height
            p12_x, p12_y = p11_x - level_sign_base, p11_y
            parallelogram_points = [
                (p9_x, p9_y),
                (p10_x, p10_y),
                (p11_x, p11_y),
                (p12_x, p12_y),
            ]
            draw.polygon(
                parallelogram_points,
                fill=(165, 89, 255, 255) # 紫色
            )

            if arg == "level":
                text_data.append(
                    {
                        # 等级
                        'text': key,
                        'position': (p9_x + 18, p9_y - 3),
                        'font': level_font,
                        'color': 'black',
                    }
                )
            elif arg == "version":
                text_data.append(
                    {
                        # 版本
                        'text': self.res_mgr.version_abbr_map.get(key, key),
                        'position': (p9_x + 15, p9_y - 1),
                        'font': level_font,
                        'color': 'black',
                    }
                )
            elif arg == "genre":
                text_data.append(
                    {
                        # 分类
                        'text': self.res_mgr.genre_abbr_map.get(key, key),
                        'position': (p9_x + 17, p9_y - 1),
                        'font': level_font,
                        'color': 'black',
                    }
                )

            # 进度条
            ratio = value['user_op'] / value['total_op'] if value['total_op'] else 0
            progress_base = min(int(progress_bar_base * ratio), progress_bar_base)
            p5_x, p5_y = bg_x0 + progress_bar_x0, bg_y0 + progress_bar_y0 + index * bg_spacing
            p6_x, p6_y = p5_x + progress_base, p5_y
            p7_x, p7_y = round(p6_x - progress_bar_height / progress_bar_tan_a), p6_y + progress_bar_height
            p8_x, p8_y = p7_x - progress_base, p7_y
            parallelogram_points = [
                (p5_x, p5_y),
                (p6_x, p6_y),
                (p7_x, p7_y),
                (p8_x, p8_y),
            ]
            draw.polygon(
                parallelogram_points,
                fill=(86, 236, 24, 255), # 绿色
            )

            text_data.append(
                {
                    # OP百分比
                    'text': f"{math.floor(ratio * 10000 + 1e-10) / 10000:.2%}",
                    'position': (round((p5_x + p5_x + progress_bar_base) / 2), (p5_y + p7_y) // 2),
                    'font': progress_font,
                    'color': 'black',
                    'anchor': 'mm',
                }
            )

            for Index in range(7):
                p13_x, p13_y = bg_x0 + small_para_x0 + Index * small_para_spacing, bg_y0 + small_para_y0 + index * bg_spacing
                p14_x, p14_y = p13_x + small_para_base, p13_y
                p15_x, p15_y = round(p14_x - small_para_height / small_para_tan_a), p14_y + small_para_height
                p16_x, p16_y = p15_x - small_para_base, p15_y
                parallelogram_points = [
                    (p13_x, p13_y),
                    (p14_x, p14_y),
                    (p15_x, p15_y),
                    (p16_x, p16_y),
                ]
                draw.polygon(
                    parallelogram_points,
                    fill=small_para_color[Index]
                )

                text_data.append(
                    {
                        # 小标题
                        'text': small_texts[Index],
                        'position': (p13_x + 12, p13_y - 2),
                        'font': small_text_font,
                        'color': 'black',
                    }
                )

                if Index < 6:
                    text_data.append(
                        {
                            # 数字
                            'text': str(value[small_texts_list[Index]]),
                            'position': (p13_x + 10, p13_y + 21),
                            'font': num_font,
                            'color': 'black',
                        }
                    )
                else:
                    text_data.append(
                        {
                            # OVERPOWER数字
                            'text': f"{value['user_op']:.2f} / {value['total_op']:.1f}",
                            'position': (p13_x + 10, p13_y + 23),
                            'font': op_font,
                            'color': 'black',
                        }
                    )

            index += 1

        # 添加文字
        for item in text_data:
            draw.text(item['position'], item['text'], 
                    fill=item['color'], font=item['font'],
                    anchor=item.get('anchor'))

        # 保存图片
        if output_path is None:
            random_name = ''.join(random.choices(string.ascii_letters + string.digits, k=8))
            output_path = self.temp_dir / f"overpower_{random_name}.webp"
        
        output_path = await asyncio.to_thread(self.save_compact_webp, canvas, output_path)
        return str(output_path)
    
    async def create_list_image(self, data, player_name="CHUNITHM", output_path=None, rating_possession="normal"):
        background_path = self.bgs_dir / 'general_bg.png'

        # 画布尺寸
        canvas_width = 1600
        canvas_height = 245

        for const, value in data.items():
            songs = value['songs']
            row_num = (len(songs) + 7) // 8
            canvas_height += 120 + row_num * 221 + 25

        # 加载背景图片
        if background_path and os.path.exists(background_path):
            # 加载背景图片并调整到画布大小
            background = Image.open(background_path).convert('RGBA')
            background = background.resize((canvas_width, canvas_height), Image.Resampling.LANCZOS)
            canvas = background.copy()
        else:
            # 没有背景图片，使用纯色背景
            canvas = Image.new('RGB', (canvas_width, canvas_height), (20, 20, 30))

        # 确保后续 alpha 合成稳定
        canvas = canvas.convert('RGBA')

        # 在顶部画一个平行四边形（ID框）
        name_frame_base = 430
        name_frame_height = 100
        name_frame_tan_a = 3
        p5_x, p5_y = 110, 70
        p6_x, p6_y = p5_x + name_frame_base, p5_y
        p7_x, p7_y = round(p6_x - name_frame_height / name_frame_tan_a), p6_y + name_frame_height
        p8_x, p8_y = p7_x - name_frame_base, p7_y

        parallelogram_points = [
            (p5_x, p5_y),
            (p6_x, p6_y),
            (p7_x, p7_y),
            (p8_x, p8_y),
        ]
        canvas = self.draw_shadow_parallelogram(
            canvas,
            points=parallelogram_points,
            fill=(255, 255, 255, 235),
            shadow_offset=(3, 3),
            shadow_color=(15, 25, 70, 130),
            blur_radius=10,
        )
        self._fill_name_frame(canvas, parallelogram_points, rating_possession)

        # 玩家昵称
        name_font = ImageFont.truetype(self.fonts_dir / 'LINESeedJP_TTF_Bd.ttf', 64)
        name_x = 320
        name_y = 120

        text_data = [
            {
                # 昵称
                'text': unicodedata.normalize("NFKC", player_name), # 全角转半角
                'position': (name_x, name_y),
                'font': name_font,
                'color': 'black',
                'anchor': 'mm'
            },
        ]

        # 定数框参数
        frame_base = 250
        frame_height = 75
        frame_tan_a = 3

        # 圆角矩形底
        col_num = 8
        bg_x0, bg_y0 = 81, 120
        bg_width = 157
        bg_height = 195
        bg_spacing_x = 183
        bg_spacing_y = 221
        rect_specs = []
        long_rect_specs = []

        top_y = 220
        
        for const, value in data.items():
            songs = value['songs']
            # 在左边画一个平行四边形（定数框）
            p1_x, p1_y = 110, top_y
            p2_x, p2_y = p1_x + frame_base, p1_y
            p3_x, p3_y = round(p2_x - frame_height / frame_tan_a), p2_y + frame_height
            p4_x, p4_y = p3_x - frame_base, p3_y

            parallelogram_points = [
                (p1_x, p1_y),
                (p2_x, p2_y),
                (p3_x, p3_y),
                (p4_x, p4_y),
            ]
            canvas = self.draw_shadow_parallelogram(
                canvas,
                points=parallelogram_points,
                fill=(255, 255, 255, 235),
                shadow_offset=(3, 3),
                shadow_color=(15, 25, 70, 130),
                blur_radius=10,
            )

            # 统计信息的圆角矩形底
            long_rect_specs.append(
                {
                    'xy': (400, top_y - 5, 1515, top_y + 80),
                    'radius': 20,
                    'fill': (255, 255, 255, 255),
                    'shadow_offset': (3, 3),
                    'shadow_color': (15, 25, 70, 130),
                    'blur_radius': 10,
                }
            )

            # 单曲圆角矩形底
            index = 0
            for key, song in songs.items():
                await asyncio.sleep(0)
                level_index = song.get('level_index', -1)
                x1 = bg_x0 + (index % col_num) * bg_spacing_x
                y1 = top_y + bg_y0 + (index // col_num) * bg_spacing_y
                x2 = x1 + bg_width
                y2 = y1 + bg_height

                # 背景颜色
                color = (255, 255, 255, 255) # 默认为白色
                if level_index == 4: 
                    color = (30, 30, 30, 255) # 灰色
                elif level_index == 3:
                    color = (165, 89, 255, 255) # 紫色
                elif level_index == 2:
                    color = (255, 0, 0, 255) # 红色
                elif level_index == 1:
                    color = (255, 192, 0, 255) # 橙色
                elif level_index == 0:
                    color = (0, 176, 80, 255) # 绿色

                rect_specs.append(
                    {
                        'xy': (x1, y1, x2, y2),
                        'radius': 31,
                        'top_color': color,
                        'bottom_color': (255, 255, 255, 255),
                        'transition_center': 0.7,
                        'transition_width': 0.28,
                        'shadow_offset': (3, 3),
                        'shadow_color': (15, 25, 70, 130),
                        'shadow_blur': 10,
                    }
                )
                index += 1

            row_num = (len(songs) + col_num - 1) // col_num
            top_y += bg_y0 + row_num * bg_spacing_y + 25

        for spec in rect_specs:
            canvas = self.draw_shadow_gradient_rounded_rect(canvas, **spec)

        for spec in long_rect_specs:
            canvas = self.draw_shadow_rounded_rect(canvas, **spec)

        if isinstance(next(iter(data)), (int, float)) or (isinstance(next(iter(data)), str) and next(iter(data))[0].isdigit()):
            const_font = ImageFont.truetype(self.fonts_dir / 'OPPO Sans 4.0.ttf', 52)
            const_font.set_variation_by_name('Bold')
        else:
            const_font = ImageFont.truetype(self.fonts_dir / 'OPPO Sans 4.0.ttf', 46)
            const_font.set_variation_by_name('SemiBold')

        # 玩家昵称
        name_font = ImageFont.truetype(self.fonts_dir / 'LINESeedJP_TTF_Bd.ttf', 52)
        name_x = 311
        name_y = 122

        text_data = [
            {
                # 昵称
                'text': unicodedata.normalize("NFKC", player_name), # 全角转半角
                'position': (name_x, name_y),
                'font': name_font,
                'color': 'black',
                'anchor': 'mm'
            },
        ]

        draw = ImageDraw.Draw(canvas, 'RGBA')
        
        small_base = 16
        jacket_size = 170
        jacket_radius = 26

        small_para_x0 = 440
        small_para_y0 = 13
        small_para_base = 7
        small_para_height = 21
        small_para_tan_a = 3
        small_para_spacing = 97
        small_para_color = [
            (0, 0, 0, 255), # 黑色
            (236, 48, 138, 255), # 玫红色
            (235, 155, 15, 255), # 橙色
            (70, 210, 20, 255), # 绿色
            (236, 48, 138, 255), # 玫红色
            (235, 155, 15, 255), # 橙色
            (48, 139, 236, 255), # 蓝色
            (0, 0, 0, 255), # 黑色
        ]

        small_texts = ["ALL", "AJC", "AJ", "FC", "SSS+", "SSS", "SS+", "OVERPOWER (只计算最高难度谱)"]
        small_text_font = ImageFont.truetype(self.fonts_dir / 'OPPO Sans 4.0.ttf', 22)
        small_texts_list = ["all", "ajc", "aj", "fc", "sssp", "sss", "ssp"]

        num_font = ImageFont.truetype(self.fonts_dir / 'OPPO Sans 4.0.ttf', 30)
        num_font.set_variation_by_name('SemiBold')

        op_font = ImageFont.truetype(self.fonts_dir / 'OPPO Sans 4.0.ttf', 26)
        op_font.set_variation_by_name('SemiBold')

        score_font = ImageFont.truetype(self.fonts_dir / 'OPPO Sans 4.0.ttf', 28)
        score_font.set_variation_by_name('SemiBold')

        # 角标
        right_x0 = 144
        bottom_y0 = 183
        leg_len1 = 27
        leg_len2 = 54
        p9_x0, p9_y0 = right_x0, bottom_y0 - leg_len2
        p10_x0, p10_y0 = right_x0, bottom_y0 - leg_len1
        p11_x0, p11_y0 = right_x0 - leg_len1, bottom_y0
        p12_x0, p12_y0 = right_x0 - leg_len2, bottom_y0

        top_y = 220

        for const, value in data.items():
            songs = value['songs']
            count = value['count']

            p1_x, p1_y = 110, top_y
            p2_x, p2_y = p1_x + frame_base, p1_y
            p3_x, p3_y = round(p2_x - frame_height / frame_tan_a), p2_y + frame_height
            p4_x, p4_y = p3_x - frame_base, p3_y

            # 左侧的绿色平行四边形
            parallelogram_points = [
                (p1_x, p1_y),
                (p1_x + small_base, p2_y),
                (p4_x + small_base, p3_y),
                (p4_x, p4_y),
            ]
            draw.polygon(
                parallelogram_points,
                fill=(0, 204, 107, 255) # 绿色
            )
            
            # 右侧的紫色平行四边形
            parallelogram_points = [
                (p2_x - small_base, p1_y),
                (p2_x, p2_y),
                (p3_x, p3_y),
                (p3_x - small_base, p4_y),
            ]
            draw.polygon(
                parallelogram_points,
                fill=(165, 89, 255, 255) # 紫色
            )

            const_x = 220
            const_y = top_y + 38

            if isinstance(const, str):
                const_text = const
            else:
                const_text = f"{const:.1f}"

            text_data.append(
                {
                    'position': (const_x, const_y),
                    'text': const_text,
                    'color': (0, 0, 0, 255),
                    'font': const_font,
                    'anchor': 'mm'
                }
            )

            # 统计信息
            for index in range(8):
                p13_x, p13_y = small_para_x0 + index * small_para_spacing, top_y + small_para_y0
                p14_x, p14_y = p13_x + small_para_base, p13_y
                p15_x, p15_y = round(p14_x - small_para_height / small_para_tan_a), p14_y + small_para_height
                p16_x, p16_y = p15_x - small_para_base, p15_y
                parallelogram_points = [
                    (p13_x, p13_y),
                    (p14_x, p14_y),
                    (p15_x, p15_y),
                    (p16_x, p16_y),
                ]
                draw.polygon(
                    parallelogram_points,
                    fill=small_para_color[index]
                )

                text_data.append(
                    {
                        # 小标题
                        'text': small_texts[index],
                        'position': (p13_x + 12, p13_y - 2),
                        'font': small_text_font,
                        'color': 'black',
                    }
                )

                if index < 7:
                    text_data.append(
                        {
                            # 数字
                            'text': str(count.get(small_texts_list[index], 0)),
                            'position': (p13_x + 10, p13_y + 23),
                            'font': num_font,
                            'color': 'black',
                        }
                    )
                else:
                    if count['total_op'] < 1e-10:
                        text_data.append(
                            {
                                # OVERPOWER数字
                                'text': "0.00 / 0.0 ( - %)",
                                'position': (p13_x + 10, p13_y + 25),
                                'font': op_font,
                                'color': 'black',
                            }
                        )
                    else:
                        text_data.append(
                            {
                                # OVERPOWER数字
                                'text': f"{count['user_op']:.2f} / {count['total_op']:.1f} ({math.floor(count['user_op'] / count['total_op'] * 10000 + 1e-10) / 10000:.2%})",
                                'position': (p13_x + 10, p13_y + 25),
                                'font': op_font,
                                'color': 'black',
                            }
                        )

            # 每首歌
            index = 0
            for key, song in songs.items():
                # ========== 曲绘部分 ==========
                song_id = song.get('id', 2353) # 其实2353是幻想即兴曲（
                jacket_path = await self.res_mgr.get_jacket(song_id)
                level_index = song.get('level_index', -1)

                jacket_x = bg_x0 + (index % col_num) * bg_spacing_x + 12
                jacket_y = top_y + bg_y0 + (index // col_num) * bg_spacing_y + 12

                try:
                    jacket_with_shadow = await self._render_jacket_async(
                        jacket_path, jacket_size, jacket_radius
                    )

                    # 计算偏移（因为有扩展区域）
                    blur_extension = 6 * 3  # blur_radius * 3
                    canvas.paste(
                        jacket_with_shadow,
                        (jacket_x - blur_extension, jacket_y - blur_extension),
                        jacket_with_shadow
                    )

                except Exception as e:
                    # 如果加载失败，画一个灰色矩形
                    fallback = Image.new('RGBA', (jacket_size, jacket_size), (200, 200, 200))
                    canvas.paste(fallback, (jacket_x - 5, jacket_y - 5), fallback)
                    
                    # 添加文字
                    text_img = Image.new('RGBA', (jacket_size, jacket_size), (0, 0, 0, 0))
                    text_draw = ImageDraw.Draw(text_img)
                    text_draw.text((jacket_size//2 - 40, jacket_size//2 - 10), 
                                "No Image", fill=(100, 100, 100))
                    canvas.paste(text_img, (jacket_x, jacket_y), text_img)

                # 成绩
                if song.get('score', 0) < 1000:
                    delta_y = 161
                else:
                    delta_y = 160
                text_data.append(
                    {
                        # 分数
                        'text': f"{song.get('score', 0):,}",
                        'position': (jacket_x + 68, jacket_y + delta_y),
                        'font': score_font,
                        'color': 'black',
                        'anchor': 'mm',
                    }
                )

                # FC / AJ / AJC标识
                p9 = (jacket_x + p9_x0, jacket_y + p9_y0)
                p10 = (jacket_x + p10_x0, jacket_y + p10_y0)
                p11 = (jacket_x + p11_x0, jacket_y + p11_y0)
                p12 = (jacket_x + p12_x0, jacket_y + p12_y0)

                color = (255, 255, 255, 255) # 默认为白色
                if song['full_combo'] == 'fullcombo':
                    color = (86, 236, 24, 255) # 绿色
                elif song['full_combo'] == 'alljustice':
                    color = (251, 173, 29, 255) # 橙色
                elif song['full_combo'] == 'alljusticecritical':
                    self.paste_gradient_polygon(
                        canvas,
                        [p9, p10, p11, p12],
                        [
                            (255, 140, 140, 255),  # 柔和红
                            (255, 170, 150, 255),  # 橙红
                            (245, 180, 120, 255),  # 橙金
                            (230, 190, 110, 255),  # 暗橙黄
                            (200, 200, 130, 255),  # 黄绿
                            (160, 210, 180, 255),  # 蓝绿
                            (130, 200, 220, 255),  # 浅蓝
                            (100, 160, 210, 255),  # 中蓝
                            (80, 130, 200, 255),   # 深蓝
                        ],
                        angle_deg=135
                    )

                if color != (255, 255, 255, 255):
                    # 绘制梯形
                    draw.polygon(
                        [p9, p10, p11, p12],
                        fill=color # 填充颜色
                    )

                index += 1
            
            row_num = (len(songs) + col_num - 1) // col_num
            top_y += bg_y0 + row_num * bg_spacing_y + 25

        small_name_base = 20

        # 左侧的绿色平行四边形
        parallelogram_points = [
            (p5_x, p5_y),
            (p5_x + small_name_base, p6_y),
            (p8_x + small_name_base, p7_y),
            (p8_x, p8_y),
        ]
        draw.polygon(
            parallelogram_points,
            fill=(0, 204, 107, 255) # 绿色
        )
        
        # 右侧的紫色平行四边形
        parallelogram_points = [
            (p6_x - small_name_base, p5_y),
            (p6_x, p6_y),
            (p7_x, p7_y),
            (p7_x - small_name_base, p8_y),
        ]
        draw.polygon(
            parallelogram_points,
            fill=(165, 89, 255, 255) # 紫色
        )

        # 添加文字
        for item in text_data:
            draw.text(item['position'], item['text'], 
                    fill=item['color'], font=item['font'],
                    anchor=item.get('anchor'))

        # 保存图片
        if output_path is None:
            random_name = ''.join(random.choices(string.ascii_letters + string.digits, k=8))
            output_path = self.temp_dir / f"list_{random_name}.webp"
        
        output_path = await asyncio.to_thread(self.save_compact_webp, canvas, output_path)
        return str(output_path)
