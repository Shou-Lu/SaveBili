from __future__ import annotations

import asyncio
import re
from typing import Optional
from urllib.parse import parse_qs, urlparse

import aiohttp

from astrbot.api import logger

from .ytdlp_downloader import (
    detect_platform,
    extract_urls,
    is_short_link as is_ytdlp_short_link,
    is_supported_url as is_ytdlp_supported_url,
)


class UrlMixin:
    """B 站/多平台链接识别、短链解析与输入类型判断。"""

    # B 站短链域名（分享链接常见形式：https://b23.tv/xxxx）
    SHORT_URL_HOSTS = {
        "b23.tv",
        "bili2233.cn",
        "bili22.cn",
        "bili23.cn",
        "bili33.cn",
    }
    # 匹配 B 站链接（允许不带 http/https 前缀），只匹配 ASCII URL 字符，
    # 避免把链接后面的中文分享文案一起吞掉。
    BILI_URL_PATTERN = re.compile(
        r"(?<![A-Za-z0-9\-._/])(?:https?://)?(?:[A-Za-z0-9-]+\.)*"
        r"(?:bilibili\.com|b23\.tv|bili2233\.cn|bili22\.cn|bili23\.cn|bili33\.cn)"
        r"/[A-Za-z0-9\-._~:/?#\[\]@!$&'()*+,;=%]*",
        re.I,
    )
    URL_TRAILING_CHARS = " \t\r\n\"'`.,;:!?，。；：！？、）)]}】》」』”’…"

    @staticmethod
    def _generic_headers() -> dict:
        return {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                          "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        }

    def extract_bvid_or_url(self, text: str) -> Optional[str]:
        match = self.BILI_URL_PATTERN.search(text)
        if match:
            url = match.group(0).rstrip(self.URL_TRAILING_CHARS)
            if url.lower().startswith(("http://", "https://")):
                return url
            return f"https://{url}"
        m = re.search(r'BV[0-9A-Za-z]{10}', text)
        if m:
            return m.group(0)
        m = re.search(r'av(\d+)', text, re.I)
        if m:
            return f"av{m.group(1)}"
        return None

    def extract_media_target(self, text: str) -> Optional[str]:
        """从消息里提取可下载目标：优先 B 站，其次 yt-dlp 支持的平台。"""
        if not text:
            return None
        target = self.extract_bvid_or_url(str(text))
        if target:
            return target
        if not self.ytdlp_enabled:
            return None
        for url in extract_urls(str(text)):
            if is_ytdlp_supported_url(url, self.ytdlp_allow_any_site):
                return url
        return None

    @classmethod
    def _is_bilibili_target(cls, text: str) -> bool:
        """判断输入是否是 B 站链接/ID，用于分流到原生解析。"""
        value = (text or "").strip()
        if re.match(r'^(BV[0-9A-Za-z]{10}|av\d+|cv\d+|(?:ep|ss)\d+|\d{11,})$', value, re.I):
            return True
        try:
            parsed = urlparse(value if "://" in value else f"https://{value}")
            host = (parsed.hostname or "").lower()
        except Exception:
            return False
        return host == "bilibili.com" or host.endswith(".bilibili.com") or host in cls.SHORT_URL_HOSTS

    @classmethod
    def _is_short_url(cls, url: str) -> bool:
        try:
            host = (urlparse(url).hostname or "").lower()
        except Exception:
            return False
        return host in cls.SHORT_URL_HOSTS

    async def _resolve_once(self, url: str, headers: dict) -> Optional[str]:
        """请求短链并返回重定向后的最终地址，HEAD 不可用时回退 GET。"""
        session = self.session
        created = False
        if session is None or session.closed:
            session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=15, connect=8, sock_read=10)
            )
            created = True
        try:
            for method in ("HEAD", "GET"):
                async def _probe():
                    async with session.request(
                        method, url, allow_redirects=True, headers=headers
                    ) as resp:
                        return str(resp.url)

                try:
                    final_url = await asyncio.wait_for(_probe(), timeout=10.0)
                except Exception as e:
                    logger.debug(f"[短链] {method} 请求失败 {url}: {e}")
                    continue
                if final_url and final_url != url:
                    return final_url
        finally:
            if created:
                await session.close()
        return None

    async def resolve_short_url(self, url: str) -> Optional[str]:
        """把 b23.tv 等短链解析成真实的 B 站链接；非短链原样返回。"""
        if not self._is_short_url(url):
            return url

        headers = self._bili_headers()
        current = url
        for _ in range(3):
            final_url = await self._resolve_once(current, headers)
            if not final_url or final_url == current:
                break
            current = final_url
            if not self._is_short_url(current):
                logger.info(f"[短链] {url} -> {current}")
                return current

        # 网络解析失败时，b23.tv/BVxxx、b23.tv/avxxx 这类短链本身已带视频 ID，直接兜底
        m = re.search(r'/(BV[0-9A-Za-z]{10})', url)
        if m:
            logger.warning(f"[短链] 跳转解析失败，按路径提取视频 ID: {m.group(1)}")
            return m.group(1)
        m = re.search(r'/(av\d+)', url, re.I)
        if m:
            logger.warning(f"[短链] 跳转解析失败，按路径提取视频 ID: {m.group(1)}")
            return m.group(1).lower()

        logger.warning(f"[短链] 解析失败，未获取到跳转地址: {url}")
        return None

    def detect_input_type(self, text: str) -> dict:
        text = text.strip()
        if not text:
            return {"type": "unknown", "id": ""}
        if re.match(r'^(BV[0-9A-Za-z]{10})$', text):
            return {"type": "video", "id": text}
        if re.match(r'^av(\d+)$', text, re.I):
            return {"type": "video", "id": text}
        if re.match(r'^(cv\d+)$', text, re.I):
            return {"type": "article", "id": text}
        if re.match(r'^(ep|ss)(\d+)$', text, re.I):
            return {"type": "bangumi", "id": text}
        if re.match(r'^(\d+)$', text) and len(text) > 10:
            return {"type": "opus", "id": text}
        try:
            parsed = urlparse(text)
            path = parsed.path
            query = parse_qs(parsed.query)
        except Exception:
            return {"type": "unknown", "id": ""}
        for pattern, t in [(r'/bangumi/play/(ep|ss)(\d+)', "bangumi"), (r'/video/(BV[0-9A-Za-z]{10}|av\d+)', "video"), (r'/read/(cv\d+)', "article"), (r'/opus/(\d+)', "opus")]:
            m = re.search(pattern, path)
            if m:
                return {"type": t, "id": m.group(1) if t != 'bangumi' else f"{m.group(1)}{m.group(2)}"}
        if 'collectiondetail' in path and 'sid' in query:
            return {"type": "collection", "id": query['sid'][0], "mid": query.get('mid', [''])[0]}
        if 'favlist' in path and 'fid' in query:
            return {"type": "favlist", "id": query['fid'][0], "mid": query.get('mid', [''])[0]}
        m = re.search(r'BV[0-9A-Za-z]{10}', text)
        return {"type": "video", "id": m.group(0)} if m else {"type": "unknown", "id": ""}

    async def _resolve_platform_short_url(self, url: str) -> str:
        """抖音/小红书短链：尽力跟随跳转，失败时把原始链接交给 yt-dlp。"""
        if not is_ytdlp_short_link(url):
            return url
        resolved = await self._resolve_once(url, self._generic_headers())
        if not resolved:
            return url
        platform = detect_platform(resolved)
        if not platform:
            return url
        # 抖音的风控验证页/首页不是作品页，交回原始短链让 yt-dlp 自己处理
        if platform == "douyin" and not (
            re.search(r"/(?:share/)?(?:video|note)/\d+", resolved)
            or re.search(r"[?&]modal_id=\d+", resolved)
        ):
            return url
        logger.info(f"[短链] {url} -> {resolved}")
        return resolved

