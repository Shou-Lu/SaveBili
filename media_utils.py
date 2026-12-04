from __future__ import annotations

import re
import time

import astrbot.api.message_components as Comp

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent

from .ytdlp_downloader import PLATFORM_LABELS


class MediaMixin:
    """解析卡片文案、占位符模板与消息组件拼装。"""

    @staticmethod
    def _safe_filename(title: str, limit_bytes: int = 150) -> str:
        """清掉非法字符并按 UTF-8 字节数截断。

        Linux 文件名上限是 255 字节，中文标题按字符数截断很容易超限；
        这里按字节截断，给时间戳后缀留出余量。
        """
        name = re.sub(r'[\\/*?:"<>|\x00-\x1f]', "_", title or "").strip() or "video"
        if len(name.encode("utf-8")) > limit_bytes:
            name = name.encode("utf-8")[:limit_bytes].decode("utf-8", "ignore").rstrip()
        return name or "video"

    def _format_desc(self, desc: str, max_len: int = 120) -> str:
        desc = re.sub(r'\s+', ' ', (desc or "").strip())
        return (desc[:max_len] + "...") if len(desc) > max_len else (desc or "（无简介）")

    def build_video_notify(self, info: dict, downloading: bool = True) -> str:
        stat = info.get("stat", {}) or {}
        prefix = "正在下载" if downloading else "视频信息"
        return f"{prefix}：\n{info.get('title', '未知')}\n\nUP主：{info.get('owner', '未知')}\n简介：{self._format_desc(info.get('desc'))}\n目前播放量：{stat.get('view', 0):,}"

    def build_bangumi_notify(self, info: dict, ep_title: str, index: str, downloading: bool = True) -> str:
        prefix = "正在下载番剧" if downloading else "番剧信息"
        return f"{prefix}：\n{info.get('title', '未知')}\n集数：{index} / 共 {len(info.get('episodes', []))} 集\n\n本集标题：{ep_title or '（无标题）'}\n简介：{self._format_desc(info.get('desc'))}"

    def build_ytdlp_notify(self, info: dict, downloading: bool = True) -> str:
        platform = PLATFORM_LABELS.get(info.get("platform"), info.get("platform") or "多平台")
        prefix = "正在下载" if downloading else "视频信息"
        lines = [f"{prefix}（{platform}）：", info.get("title") or "未知", ""]
        lines.append(f"作者：{info.get('uploader') or '未知'}")
        duration = self._format_duration(info.get("duration"))
        if duration:
            lines.append(f"时长：{duration}")
        desc = self._format_desc(info.get("description"), 120)
        if desc and desc != "（无简介）":
            lines.append(f"简介：{desc}")
        if int(info.get("playlist_count") or 0) > 1:
            lines.append(f"（检测到 {info['playlist_count']} 个条目，仅下载第 1 个）")
        return "\n".join(lines)

    @staticmethod
    def _format_duration(seconds) -> str:
        try:
            total = int(seconds)
        except (TypeError, ValueError):
            return ""
        if total <= 0:
            return ""
        hours, rem = divmod(total, 3600)
        minutes, secs = divmod(rem, 60)
        if hours:
            return f"{hours}:{minutes:02d}:{secs:02d}"
        return f"{minutes}:{secs:02d}"

    @staticmethod
    def _format_count(value) -> str:
        try:
            return f"{int(value):,}"
        except (TypeError, ValueError):
            return ""

    @staticmethod
    def _desc_text(desc: str, max_len: int = 120) -> str:
        text = re.sub(r"\s+", " ", (desc or "").strip())
        if not text:
            return ""
        return text[:max_len] + ("..." if len(text) > max_len else "")

    @staticmethod
    def _format_ts_date(timestamp) -> str:
        try:
            return time.strftime("%Y-%m-%d", time.localtime(int(timestamp)))
        except (TypeError, ValueError, OSError):
            return ""

    @staticmethod
    def _format_upload_date(value) -> str:
        text = str(value or "").strip()
        if len(text) == 8 and text.isdigit():
            return f"{text[:4]}-{text[4:6]}-{text[6:]}"
        return text

    @staticmethod
    def _apply_template(template: str, context: dict) -> str:
        """替换 {placeholder}；未知占位符保持原样，{image} 交给消息链处理。"""
        def repl(match):
            key = match.group(1)
            if key == "image":
                return match.group(0)
            if key not in context:
                return match.group(0)
            value = context.get(key)
            return "" if value is None else str(value)

        return re.sub(r"\{([a-zA-Z_][a-zA-Z0-9_]*)\}", repl, template or "")

    @staticmethod
    def _normalize_image_url(url: str) -> str:
        if not url:
            return ""
        if url.startswith("//"):
            return "https:" + url
        if url.startswith(("http://", "https://")):
            return url
        return "https://" + url

    def _result(self, event: AstrMessageEvent, text: str = "", cover_url: str = "", images=None):
        """把文案与图片合并成一条消息链。

        模仿 bili_resolver 的发送方式：连续文本只生成一个 Plain 段，图片统一用 URL 引用，
        既不会把同一段内容拆成多条消息，也不必为封面落临时文件。
        """
        chain = []
        cover = self._image_component(self._normalize_image_url(cover_url))
        if cover is not None:
            chain.append(cover)
        for img in images or []:
            comp = self._image_component(self._normalize_image_url(img))
            if comp is not None:
                chain.append(comp)
        if text:
            chain.append(Comp.Plain(text))
        if not chain:
            return None
        if len(chain) == 1 and text:
            return event.plain_result(text)
        return event.chain_result(chain)

    def _render_parsed_card(
        self,
        event: AstrMessageEvent,
        context: dict,
        default_text: str,
        cover_url: str = "",
    ):
        """按自定义模板生成解析卡片；模板为空时使用内置文案。

        `{image}` 会插入封面，并且可以放在模板任意位置；模板未包含该占位符时
        不发送封面。模板渲染为空时回退到内置文案，避免无响应。
        """
        template = (self.parse_template or "").strip()
        if not template:
            return self._result(event, default_text, cover_url)

        ctx = dict(context or {})
        # 常用别名，模板里写 {author} / {description} 也能用
        ctx.setdefault("author", ctx.get("owner", ""))
        ctx.setdefault("uploader", ctx.get("owner", ""))
        ctx.setdefault("description", ctx.get("desc", ""))
        ctx.setdefault("play", ctx.get("view", ""))
        ctx.setdefault("cover", ctx.get("image", ""))

        text = self._apply_template(template, ctx)
        image_url = cover_url or ctx.get("image") or ""

        if "{image}" in text:
            before, _, after = text.partition("{image}")
            after = after.replace("{image}", "")
            chain = []
            if before.strip():
                chain.append(Comp.Plain(before.strip("\n")))
            if image_url:
                image = self._image_component(self._normalize_image_url(image_url))
                if image is not None:
                    chain.append(image)
            if after.strip():
                chain.append(Comp.Plain(after.strip("\n")))
            if not chain:
                return self._result(event, default_text, cover_url)
            if len(chain) == 1 and isinstance(chain[0], Comp.Plain):
                return event.plain_result(chain[0].text)
            return event.chain_result(chain)

        text = text.replace("{image}", "").strip()
        if not text:
            return self._result(event, default_text, cover_url)
        return event.plain_result(text)

    @staticmethod
    def _image_component(url: str):
        """URL 不合法时跳过图片而不是让整条消息发送失败。"""
        if not url:
            return None
        try:
            return Comp.Image.fromURL(url)
        except Exception:
            logger.warning(f"[消息] 封面地址无效，已跳过: {url}")
            return None

    def _html_to_text(self, html: str) -> str:
        if not html: return ""
        html = re.sub(r'<[^>]+>', '', re.sub(r'<img[^>]*>', '[图片]', re.sub(r'</h[1-6]>', '\n\n', re.sub(r'<br\s*/?>', '\n', re.sub(r'</p>', '\n\n', html, flags=re.I), flags=re.I), flags=re.I), flags=re.I))
        return re.sub(r'\n{3,}', '\n\n', html.replace("&nbsp;", " ").replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&").replace("&quot;", '"').replace("&#39;", "'")).strip()

