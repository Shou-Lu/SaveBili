import re
import os
import time
import json
import asyncio
import tempfile
import aiohttp
import traceback
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import filter, AstrMessageEvent
from astrbot.api.star import Context, Star
import astrbot.api.message_components as Comp

from .plugin_api import PluginAPI
from .storage import StorageMixin
from .ffmpeg_tools import FFmpegMixin
from .bilibili_api import BilibiliMixin
from .url_utils import UrlMixin
from .media_utils import MediaMixin
from .ytdlp_downloader import (
    PLATFORM_LABELS,
    SUPPORTED_PLATFORM_TEXT,
    YtDlpError,
    detect_platform,
    is_supported_url as is_ytdlp_supported_url,
    normalize_url as normalize_ytdlp_url,
    probe as ytdlp_probe,
    download as ytdlp_download,
    ytdlp_available,
    ytdlp_version,
)

gk_art = r"""
 ________  ________  ___      ___ _______   ________  ___  ___       ___
|\   ____\|\   __  \|\  \    /  /|\  ___ \ |\   __  \|\  \|\  \     |\  \
\ \  \___|\ \  \|\  \ \  \  /  / | \   __/|\ \  \|\ /\ \  \ \  \    \ \  \
 \ \_____  \ \   __  \ \  \/  / / \ \  \_|/_\ \   __  \ \  \ \  \    \ \  \
  \|____|\  \ \  \ \  \ \    / /   \ \  \_|\ \ \  \|\  \ \  \ \  \____\ \  \
    ____\_\  \ \__\ \__\ \__/ /     \ \_______\ \_______\ \__\ \_______\ \__\
   |\_________\|__|\|__|\|__|/       \|_______|\|_______|\|__|\|_______|\|__|
   \|_________|
"""

logger.info(gk_art)


class SaveBiliDownloader(StorageMixin, FFmpegMixin, BilibiliMixin, UrlMixin, MediaMixin, Star):

    def __init__(self, context: Context, config: AstrBotConfig | None = None):
        super().__init__(context)
        self.base_dir = Path(__file__).parent
        self.data_dir = self._get_data_dir(context)

        # 健壮地创建数据目录，任何异常都退回临时目录
        try:
            self.data_dir.mkdir(parents=True, exist_ok=True)
            if not self.data_dir.is_dir():
                raise NotADirectoryError(f"{self.data_dir} 不是目录")
        except Exception as e:
            logger.error(f"[路径] 创建数据目录失败: {e}")
            fallback = Path(tempfile.gettempdir()) / "saveany_bilibili_downloader"
            try:
                fallback.mkdir(parents=True, exist_ok=True)
            except Exception:
                fallback = Path.home() / ".saveany_bilibili_downloader"
                fallback.mkdir(parents=True, exist_ok=True)
            logger.warning(f"[路径] 已回退到: {fallback}")
            self.data_dir = fallback

        logger.info(f"[路径] 插件数据目录: {self.data_dir}")

        # 默认落到插件数据目录下，便于数据迁移与审计（不再依赖进程工作目录）
        self.download_dir = self._resolve_download_dir(None)
        self.max_size_mb = 2000.0
        self.quality = 80
        self.ffmpeg_path = None
        self.ffmpeg_status = {"status": "idle", "message": "尚未检测 FFmpeg"}
        self.ffmpeg_downloading = False

        # 多平台（yt-dlp）配置
        self.ytdlp_enabled = True
        self.ytdlp_proxy = ""
        self.ytdlp_cookie = ""
        self.ytdlp_cookiefile = ""
        self.ytdlp_allow_any_site = False

        # 群聊下载权限 / 解析行为
        self.group_download_mode = "all"          # all | whitelist | blacklist
        self.group_download_list = []             # 群号列表
        self.private_download_enabled = True
        self.parse_all_group_messages = False
        self.parse_template = ""                  # 自定义解析文本模板，空 = 内置文案
        self.auto_download_groups = []            # 无需 @/指令，检测到链接直接下载的群

        if config:
            self.download_dir = self._resolve_download_dir(config.get("download_dir"))
            self.max_size_mb = float(config.get("max_size_mb", self.max_size_mb))
            self.quality = int(config.get("quality", self.quality))
            self.ytdlp_enabled = bool(config.get("ytdlp_enabled", self.ytdlp_enabled))
            self.ytdlp_proxy = str(config.get("ytdlp_proxy", "") or "").strip()
            self.ytdlp_cookie = str(config.get("ytdlp_cookie", "") or "").strip()
            self.ytdlp_cookiefile = str(config.get("ytdlp_cookiefile", "") or "").strip()
            self.ytdlp_allow_any_site = bool(
                config.get("ytdlp_allow_any_site", self.ytdlp_allow_any_site)
            )
            self.group_download_mode = str(
                config.get("group_download_mode", self.group_download_mode) or "all"
            ).lower()
            self.group_download_list = self._normalize_group_list(
                config.get("group_download_list", self.group_download_list)
            )
            self.private_download_enabled = bool(
                config.get("private_download_enabled", self.private_download_enabled)
            )
            self.parse_all_group_messages = bool(
                config.get("parse_all_group_messages", self.parse_all_group_messages)
            )
            self.parse_template = str(config.get("parse_template", "") or "").strip()
            self.auto_download_groups = self._normalize_group_list(
                config.get("auto_download_groups", self.auto_download_groups)
            )

        self._load_plugin_config()
        self.cookies = []
        self.bilibili_cookie = ""
        self._load_cookies()
        self.stats = self._load_stats()

        self.session = None
        self.plugin_api = PluginAPI(self)
        self._recent_requests = {}
        self._pending_downloads = {}
        self._pending_ttl = 1800
        self._history_seq = {}
        self._history_records = {}
        self._history_ttl = 86400


    def ytdlp_status(self) -> dict:
        return {
            "available": ytdlp_available(),
            "version": ytdlp_version(),
            "enabled": bool(self.ytdlp_enabled),
            "platforms": SUPPORTED_PLATFORM_TEXT,
        }

    def build_help_text(self) -> str:
        lines = [
            "请提供视频链接或 B 站 BV 号。",
            "B 站：视频、番剧、专栏、动态、收藏夹、合集。",
            f"多平台：{SUPPORTED_PLATFORM_TEXT}。",
            "指令：/savebili <链接> 解析并下载；/parse <链接> 仅解析；/groupid 查看群号。",
        ]
        if not ytdlp_available():
            lines.append("提示：当前环境未安装 yt-dlp，多平台下载暂不可用。")
        return "\n".join(lines)


    async def initialize(self):
        timeout = aiohttp.ClientTimeout(total=30, connect=10, sock_read=15)
        self.session = aiohttp.ClientSession(timeout=timeout)
        try:
            os.makedirs(self.download_dir, exist_ok=True)
        except Exception as e:
            logger.warning(f"[初始化] 创建下载目录失败: {e}")
        self.plugin_api.register(self.context)
        logger.info(
            f"视频下载插件已启动 (1.3.6) 下载目录: {self.download_dir} | "
            f"yt-dlp: {ytdlp_version() or '未安装'}"
        )
        # 探测是全异步的（create_subprocess_exec），不会阻塞事件循环
        await self._detect_ffmpeg()


    def _event_target(self, event: AstrMessageEvent, url: str = "") -> Optional[str]:
        """优先从指令参数找目标，找不到再扫整条消息。"""
        return self.extract_media_target(url) or self.extract_media_target(event.message_str)

    @filter.command("savebili")
    async def savebili(self, event: AstrMessageEvent, url: str = ""):
        # 注意：不能在第一个 yield 之前调用 event.stop_event()。
        # AstrBot 的调度器检测到 is_stopped() 后会 break，不再恢复这个生成器，
        # 于是 yield 之后的下载/发送全部不会执行（表现就是“卡住没反应”）。
        try:
            target = self._event_target(event, url)
            if not target:
                yield event.plain_result(self.build_help_text())
                return
            async for result in self._handle_request(event, target, explicit=True):
                yield result
        finally:
            event.stop_event()

    @filter.command("parse", alias={"解析"})
    async def parse_link(self, event: AstrMessageEvent, url: str = ""):
        """/parse <链接>：只解析并展示信息，不下载视频。"""
        try:
            target = self._event_target(event, url)
            if not target:
                yield event.plain_result(self.build_help_text())
                return
            async for result in self._handle_request(event, target, parse_only=True):
                yield result
        finally:
            event.stop_event()

    @filter.command("groupid", alias={"群号"})
    async def group_id(self, event: AstrMessageEvent):
        """查看当前群号，便于配置下载白名单/黑名单。"""
        try:
            gid = str(event.get_group_id() or "").strip()
        except Exception:
            gid = ""
        if gid:
            yield event.plain_result(f"本群群号：{gid}")
        else:
            yield event.plain_result("当前是私聊，没有群号。")
        event.stop_event()

    async def _handle_pending_download(self, event: AstrMessageEvent, number: int):
        """用缓存的解析结果下载，不重新请求视频信息。"""
        item = self._find_pending(event, number)
        if not item:
            record = self._find_history(event, number)
            if record is not None:
                status = str(record.get("status") or "")
                if status in ("已下载", "已保存", "已发送"):
                    yield event.plain_result(
                        "该内容已经处理过；如需重新获取，请重新发送链接或使用 /savebili。"
                    )
                elif status == "待下载":
                    yield event.plain_result("该解析结果已过期，请重新发送链接。")
                else:
                    yield event.plain_result("该解析结果当前不可下载。")
            else:
                yield event.plain_result("没有找到对应的解析结果，请重新发送链接。")
            return
        if item.get("downloading"):
            yield event.plain_result("这个内容正在下载，请稍候。")
            return
        item["downloading"] = True
        ok = False
        done_status = "已下载"
        try:
            kind = item.get("kind")
            if kind == "bilibili_video":
                path = await self._perform_video_download(item["bvid"], item["info"])
                if path:
                    ok = True
                    yield event.chain_result([Comp.Video.fromFileSystem(path=path)])
                else:
                    yield event.plain_result("下载失败，可能文件过大或网络问题。")
            elif kind == "bangumi":
                path = await self._perform_bangumi_download(
                    item["ep"], item.get("bangumi_title") or ""
                )
                if path:
                    ok = True
                    yield event.chain_result([Comp.Video.fromFileSystem(path=path)])
                else:
                    yield event.plain_result("下载失败，可能文件过大或网络问题。")
            elif kind == "ytdlp":
                result, error = await self._perform_ytdlp_download(
                    item.get("url") or "",
                    item.get("info") or {},
                    item.get("platform") or "ytdlp",
                )
                if result:
                    ok = True
                    yield event.chain_result([Comp.Video.fromFileSystem(path=result["path"])])
                else:
                    yield event.plain_result(error or "下载失败，请查看控制台日志。")
            elif kind == "article":
                txt_path = self._save_article_text(
                    item.get("article_id") or "",
                    item.get("title") or "article",
                    item.get("author") or "",
                    item.get("content") or "",
                )
                ok = True
                done_status = "已保存"
                yield event.plain_result(
                    f"专栏：{item.get('title') or ''}\n作者：{item.get('author') or ''}\n\n"
                    f"正文已保存至：{txt_path}"
                )
            elif kind == "opus":
                card = self._result(
                    event,
                    f"动态内容：\n{item.get('text') or '（无文字）'}",
                    images=item.get("images") or [],
                )
                if card is not None:
                    ok = True
                    done_status = "已发送"
                    yield card
            else:
                yield event.plain_result("该解析结果暂不支持下载。")
        except Exception:
            logger.error(f"[待下载] 下载失败: {traceback.format_exc()}")
            yield event.plain_result("下载失败，请查看控制台日志。")
        finally:
            item["downloading"] = False
        if ok:
            self._update_history_status(event, item.get("num", 0), done_status)
            self._remove_pending(event, item)

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def on_message(self, event: AstrMessageEvent):
        message = event.message_str.strip()
        # /list 查看本会话解析历史；不需要 @
        if self._is_history_request(message):
            try:
                async for result in self._handle_history(event):
                    yield result
            finally:
                event.stop_event()
            return

        # 先处理「下载」/「/get 1」这类针对已解析内容的指令；即使群里没有 @ 也生效
        pending_request = self._parse_pending_request(message)
        if pending_request is not None and (pending_request > 0 or self._has_pending(event)):
            try:
                async for result in self._handle_pending_download(event, pending_request):
                    yield result
            finally:
                event.stop_event()
            return

        # 指令交给对应的指令处理器；唤醒前缀被框架剥离后消息可能以指令名开头
        if re.match(r"^/?(?:savebili|parse|解析|groupid|群号)(?:\s|$)", message):
            return

        group_id = str(event.get_group_id() or "").strip()
        # 自动下载群白名单：检测到链接就直接解析并下载，不需要 @ 或指令
        if self.is_auto_download_group(event):
            target = self.extract_media_target(message)
            if target:
                try:
                    async for result in self._handle_request(event, target, explicit=True):
                        yield result
                finally:
                    event.stop_event()
                return

        # 解析全局可用：群聊默认需要 @ 机器人；开启 parse_all_group_messages 后，
        # 普通群消息里的链接也会被解析（未 @ 时只解析、不下载）。
        is_wake = bool(event.is_at_or_wake_command)
        if not is_wake and not (self.parse_all_group_messages and group_id):
            return
        target = self.extract_media_target(message)
        if not target:
            return
        try:
            async for result in self._handle_request(event, target, parse_only=not is_wake):
                yield result
        finally:
            event.stop_event()

    async def _handle_request(self, event: AstrMessageEvent, url_or_bvid: str, parse_only: bool = False, explicit: bool = False):
        """解析输入并逐个产出待发送的消息，由 AstrBot 负责实际发送。"""
        target = (url_or_bvid or "").strip()
        if not target:
            yield event.plain_result(self.build_help_text())
            return

        # B 站短链先还原成真实链接；其它平台短链在下面尽力解析
        if self._is_short_url(target):
            target = await self.resolve_short_url(target)
            if not target:
                yield event.plain_result("短链解析失败，请检查链接是否有效或稍后重试。")
                return

        info = None
        if self._is_bilibili_target(target):
            info = self.detect_input_type(target)
            if info.get("type") == "unknown":
                info = None

        # 非 B 站目标统一走 yt-dlp
        if info is None:
            if not self.ytdlp_enabled or not ytdlp_available():
                yield event.plain_result(self.build_help_text())
                return
            target = await self._resolve_platform_short_url(target)
            target = normalize_ytdlp_url(target)
            if not is_ytdlp_supported_url(target, self.ytdlp_allow_any_site):
                yield event.plain_result("暂不支持该平台或链接。\n" + self.build_help_text())
                return
            info = {"type": "ytdlp", "id": target}

        # 解析始终可用；显式指令（/savebili、/get）可以绕过群聊的“默认下载”限制
        allow_download = (not parse_only) and (explicit or self.is_download_allowed(event))
        deny_note = "" if allow_download else self.build_download_denied_note(parse_only)
        if deny_note and not parse_only:
            try:
                denied_group = str(event.get_group_id() or "").strip()
            except Exception:
                denied_group = ""
            if denied_group:
                deny_note += f"\n本群群号：{denied_group}（可加入下载白名单）"

        # 只对真正的下载请求做 10 秒去重，避免解析和下载互相挡
        if allow_download:
            session_id = getattr(event, "unified_msg_origin", None) or getattr(event, "session_id", "default")
            key = (str(session_id), target.strip())
            now = time.time()
            if now - self._recent_requests.get(key, 0) < 10:
                logger.warning(f"检测到 10 秒内重复请求，已忽略: {target}")
                yield event.plain_result("刚刚已处理过同一链接，请稍后再试。")
                return
            self._recent_requests[key] = now

        async for result in self._dispatch(event, info, allow_download, deny_note):
            yield result

    async def _dispatch(self, event: AstrMessageEvent, info: dict, allow_download: bool = True, deny_note: str = ""):
        handlers = {
            "video": self._handle_video,
            "bangumi": self._handle_bangumi,
            "article": self._handle_article,
            "opus": self._handle_opus,
            "favlist": lambda e, i, allow, note: self._handle_list(e, "favlist", i),
            "collection": lambda e, i, allow, note: self._handle_list(e, "collection", i, info.get("mid", "")),
            "ytdlp": self._handle_ytdlp,
        }
        handler = handlers.get(info["type"])
        if handler is None:
            yield event.plain_result("暂不支持该类型的链接。")
            return

        logger.info(
            f"开始处理: type={info['type']}, id={info.get('id')}, "
            f"download={'yes' if allow_download else 'no'}"
        )
        try:
            async for result in handler(event, info["id"], allow_download, deny_note):
                if result is not None:
                    yield result
        except Exception:
            logger.error(f"处理 {info['type']} 失败: {traceback.format_exc()}")
            yield event.plain_result("处理过程中发生错误，请查看控制台日志。")

    async def _perform_ytdlp_download(self, url: str, info: dict, platform: str):
        """下载 yt-dlp 视频并记录统计；返回 (result, error_message)。"""
        platform_cookie = self.get_platform_cookie(platform)
        common = {
            "proxy": self.ytdlp_proxy,
            "cookie": platform_cookie or self.ytdlp_cookie,
            "cookiefile": "" if (platform_cookie or self.ytdlp_cookie) else self._resolve_optional_path(self.ytdlp_cookiefile),
        }
        title = info.get("title") or url
        try:
            result = await ytdlp_download(
                info.get("download_url") or url,
                out_dir=self.download_dir,
                max_size_mb=self.max_size_mb,
                ffmpeg_path=await self.find_ffmpeg(),
                **common,
            )
        except YtDlpError as e:
            logger.warning(f"[多平台] 下载失败 {url}: {e}")
            self.record_download("video", title, False, platform=platform)
            return None, f"下载失败：{e}"
        except Exception:
            logger.error(f"[多平台] 下载异常: {traceback.format_exc()}")
            self.record_download("video", title, False, platform=platform)
            return None, "下载失败，请查看控制台日志。"
        path = result.get("path")
        size = int(result.get("filesize") or 0)
        self.record_download("video", result.get("title") or title, True, size, platform=platform)
        return result, ""

    async def _handle_ytdlp(self, event, url, allow_download: bool = True, deny_note: str = ""):
        """使用 yt-dlp 解析/下载非 B 站平台的视频。"""
        platform = detect_platform(url) or "ytdlp"
        label = PLATFORM_LABELS.get(platform, platform)
        if not ytdlp_available():
            yield event.plain_result("未安装 yt-dlp，无法使用多平台下载。请检查插件依赖是否安装成功。")
            return

        platform_cookie = self.get_platform_cookie(platform)
        common = {
            "proxy": self.ytdlp_proxy,
            "cookie": platform_cookie or self.ytdlp_cookie,
            "cookiefile": "" if (platform_cookie or self.ytdlp_cookie) else self._resolve_optional_path(self.ytdlp_cookiefile),
        }
        try:
            info = await ytdlp_probe(url, **common)
        except YtDlpError as e:
            logger.warning(f"[多平台] 解析失败 {url}: {e}")
            if allow_download:
                self.record_download("video", url, False, platform=platform)
            yield event.plain_result(f"{label}解析失败：{e}")
            return
        except Exception:
            logger.error(f"[多平台] 解析异常: {traceback.format_exc()}")
            if allow_download:
                self.record_download("video", url, False, platform=platform)
            yield event.plain_result(f"{label}解析失败，请查看控制台日志。")
            return

        title = info.get("title") or url
        history_num = self._record_history(
            event,
            title,
            info.get("webpage_url") or url,
            "ytdlp",
        )
        default_text = self.build_ytdlp_notify(info, downloading=allow_download)
        context = {
            "type": "视频",
            "status": "正在下载" if allow_download else "视频信息",
            "platform": label,
            "title": title,
            "owner": info.get("uploader") or "",
            "desc": self._desc_text(info.get("description")),
            "duration": self._format_duration(info.get("duration")),
            "view": self._format_count(info.get("view")),
            "like": self._format_count(info.get("like")),
            "url": info.get("webpage_url") or url,
            "id": info.get("id") or "",
            "image": info.get("thumbnail") or "",
            "date": self._format_upload_date(info.get("upload_date")),
            "note": "",
        }
        card = self._render_parsed_card(event, context, default_text, info.get("thumbnail"))
        if card is not None:
            yield card

        if not allow_download:
            pending_id = self._register_pending(event, {
                "kind": "ytdlp",
                "url": url,
                "info": info,
                "platform": platform,
                "title": title,
                "label": "视频文件",
            }, history_num=history_num)
            yield event.plain_result(self._pending_hint(pending_id))
            return

        result, error = await self._perform_ytdlp_download(url, info, platform)
        if not result:
            self._update_history_status(event, history_num, "下载失败")
            yield event.plain_result(error)
            return
        self._update_history_status(event, history_num, "已下载")
        yield event.chain_result([Comp.Video.fromFileSystem(path=result["path"])])

    async def _perform_video_download(self, bvid: str, info: dict) -> str:
        url = await self.get_download_url(bvid, info.get("aid"), info.get("cid"))
        if not url:
            return None
        path = await self.download_file(url, info["title"], None)
        ok = bool(path and os.path.exists(path))
        self.record_download("video", info["title"], ok, os.path.getsize(path) if ok else 0)
        return path if ok else None

    async def _handle_video(self, event, bvid, allow_download: bool = True, deny_note: str = ""):
        info = await self.get_bilibili_video_info(bvid)
        if not info:
            yield event.plain_result("获取视频信息失败，请查看控制台日志。")
            return

        # 封面 + 文案合并成一条消息
        stat = info.get("stat", {}) or {}
        history_num = self._record_history(
            event,
            info.get("title") or bvid,
            f"https://www.bilibili.com/video/{bvid}",
            "video",
        )
        default_text = self.build_video_notify(info, downloading=allow_download)
        context = {
            "type": "视频",
            "status": "正在下载" if allow_download else "视频信息",
            "platform": "B 站",
            "title": info.get("title") or "",
            "owner": info.get("owner") or "",
            "desc": self._desc_text(info.get("desc")),
            "duration": self._format_duration(info.get("duration")),
            "view": self._format_count(stat.get("view")),
            "like": self._format_count(stat.get("like")),
            "url": f"https://www.bilibili.com/video/{bvid}",
            "id": bvid,
            "image": info.get("pic") or "",
            "date": self._format_ts_date(info.get("pubdate")),
            "note": "",
        }
        card = self._render_parsed_card(event, context, default_text, info.get("pic"))
        if card is not None:
            yield card

        if not allow_download:
            pending_id = self._register_pending(event, {
                "kind": "bilibili_video",
                "bvid": bvid,
                "info": info,
                "title": info.get("title") or bvid,
                "label": "视频文件",
            }, history_num=history_num)
            yield event.plain_result(self._pending_hint(pending_id))
            return

        path = await self._perform_video_download(bvid, info)
        if path:
            self._update_history_status(event, history_num, "已下载")
            yield event.chain_result([Comp.Video.fromFileSystem(path=path)])
        else:
            self._update_history_status(event, history_num, "下载失败")
            yield event.plain_result("下载失败，可能文件过大或网络问题。")

    async def _perform_bangumi_download(self, ep: dict, bangumi_title: str) -> str:
        streams = await self.get_bangumi_playurl(ep["ep_id"], ep["cid"])
        if not streams or not streams.get("video_url"):
            return None
        title = f"{bangumi_title} - {ep.get('index')} {ep.get('title')}".strip()
        path = await self.download_file(streams["video_url"], title, streams.get("audio_url"))
        ok = bool(path and os.path.exists(path))
        self.record_download("bangumi", title, ok, os.path.getsize(path) if ok else 0)
        return path if ok else None

    async def _handle_bangumi(self, event, ep_or_ss, allow_download: bool = True, deny_note: str = ""):
        bangumi = await self.get_bangumi_info(ep_or_ss)
        if not bangumi:
            yield event.plain_result("番剧信息获取失败，请查看控制台日志。")
            return
        all_episodes = bangumi.get("episodes", [])
        episodes = all_episodes
        if ep_or_ss.startswith("ep"):
            episodes = [e for e in episodes if e.get("ep_id") == int(ep_or_ss[2:])]
        if not episodes:
            yield event.plain_result("未找到可下载的剧集。")
            return
        # 整季请求只下一集，提示语并入信息卡片，不再单独发一条消息
        only_first = ep_or_ss.startswith("ss") and len(all_episodes) > 1
        if only_first:
            episodes = episodes[:1]

        for ep in episodes:
            title = f"{bangumi.get('title', '')} - {ep.get('index')} {ep.get('title')}".strip()
            history_num = self._record_history(
                event,
                title,
                f"https://www.bilibili.com/bangumi/play/ep{ep.get('ep_id')}",
                "bangumi",
            )
            note = ""
            if only_first:
                note = f"（整季共 {len(all_episodes)} 集"
                note += "，仅下载第 1 集）" if allow_download else "）"
            default_text = self.build_bangumi_notify(
                bangumi, ep.get('title'), ep.get('index'), downloading=allow_download
            )
            if note:
                default_text += f"\n\n{note}"
            context = {
                "type": "番剧",
                "status": "正在下载" if allow_download else "番剧信息",
                "platform": "B 站",
                "title": bangumi.get("title") or "",
                "owner": "B 站番剧",
                "desc": self._desc_text(bangumi.get("desc")),
                "duration": "",
                "view": "",
                "like": "",
                "url": f"https://www.bilibili.com/bangumi/play/ep{ep.get('ep_id')}",
                "id": str(ep.get("ep_id") or ""),
                "image": bangumi.get("cover") or "",
                "date": "",
                "index": str(ep.get("index") or ""),
                "episode": str(ep.get("index") or ""),
                "episodes": str(len(all_episodes)),
                "ep_title": ep.get("title") or "",
                "note": note,
            }
            card = self._render_parsed_card(event, context, default_text, bangumi.get("cover"))
            if card is not None:
                yield card

            if not allow_download:
                pending_id = self._register_pending(event, {
                    "kind": "bangumi",
                    "ep": ep,
                    "bangumi_title": bangumi.get("title") or "",
                    "title": title,
                    "label": "视频文件",
                }, history_num=history_num)
                yield event.plain_result(self._pending_hint(pending_id))
                return

            path = await self._perform_bangumi_download(ep, bangumi.get("title") or "")
            if path:
                self._update_history_status(event, history_num, "已下载")
                yield event.chain_result([Comp.Video.fromFileSystem(path=path)])
            else:
                self._update_history_status(event, history_num, "下载失败")
                yield event.plain_result(f"第 {ep.get('index')} 集下载失败。")

    async def download_file(self, download_url: str, title: str, audio_url: str = None) -> str:
        safe_title = self._safe_filename(title)
        timestamp = int(time.time())

        if not audio_url:
            file_path = os.path.join(self.download_dir, f"{safe_title}_{timestamp}.mp4")
            ok = await self._download_single_file(download_url, file_path)
            return file_path if ok else None

        video_temp = os.path.join(self.download_dir, f".{safe_title}_{timestamp}_v.mp4")
        audio_temp = os.path.join(self.download_dir, f".{safe_title}_{timestamp}_a.mp4")
        final_path = os.path.join(self.download_dir, f"{safe_title}_{timestamp}.mp4")

        try:
            logger.info(f"开始下载视频流: {title}")
            if not await self._download_single_file(download_url, video_temp):
                return None
            logger.info(f"开始下载音频流: {title}")
            if not await self._download_single_file(audio_url, audio_temp):
                return None
            logger.info(f"开始合并音视频: {title}")
            ffmpeg = await self.find_ffmpeg()
            if not ffmpeg:
                logger.error("未配置 FFmpeg")
                return None
            cmd = [ffmpeg, "-y", "-i", video_temp, "-i", audio_temp, "-c", "copy", "-map", "0:v:0", "-map", "1:a:0", final_path]
            proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
            _, stderr = await proc.communicate()
            if proc.returncode != 0:
                logger.error(f"FFmpeg 合并失败: {stderr.decode('utf-8', errors='ignore')[-500:]}")
                return None
            limit = int(self.max_size_mb * 1024 * 1024) if self.max_size_mb and self.max_size_mb > 0 else 0
            if limit and os.path.getsize(final_path) > limit:
                logger.warning(f"合并后的视频超过大小限制（{self.max_size_mb:g} MB），已删除")
                try:
                    os.remove(final_path)
                except OSError:
                    pass
                return None
            logger.info(f"音视频合并成功: {final_path}")
            return final_path
        except Exception as e:
            logger.error(f"合并过程异常: {traceback.format_exc()}")
            return None
        finally:
            for temp_file in [video_temp, audio_temp]:
                if os.path.exists(temp_file):
                    try:
                        os.remove(temp_file)
                    except OSError:
                        pass

    def _headers_for_url(self, url: str) -> dict:
        """媒体下载请求头。

        仅对 bilibili.com 主域附带 Cookie，视频/音频 CDN（bilivideo 等）只带 Referer，
        避免把登录凭据发给非 B 站主域。
        """
        headers = self._bili_headers()
        try:
            host = (urlparse(url).hostname or "").lower()
        except Exception:
            host = ""
        if not (host == "bilibili.com" or host.endswith(".bilibili.com")):
            headers.pop("Cookie", None)
        return headers

    async def _download_single_file(self, url: str, file_path: str) -> bool:
        try:
            limit = int(self.max_size_mb * 1024 * 1024) if self.max_size_mb and self.max_size_mb > 0 else 0
            timeout = aiohttp.ClientTimeout(total=1800, connect=15, sock_read=30)
            async with aiohttp.ClientSession(timeout=timeout) as download_session:
                async with download_session.get(url, headers=self._headers_for_url(url)) as resp:
                    if resp.status != 200:
                        logger.error(f"文件下载 HTTP 错误: {resp.status}")
                        return False
                    # 服务器给出 Content-Length 时先做一次预检，避免白下载
                    if limit and resp.content_length and resp.content_length > limit:
                        logger.warning(
                            f"文件超过大小限制（{resp.content_length / 1048576:.1f} MB > "
                            f"{self.max_size_mb:g} MB），已跳过"
                        )
                        return False
                    written = 0
                    exceeded = False
                    with open(file_path, "wb") as f:
                        async for chunk in resp.content.iter_chunked(1024 * 1024):
                            written += len(chunk)
                            if limit and written > limit:
                                exceeded = True
                                break
                            f.write(chunk)
                    if exceeded:
                        logger.warning(f"文件超过大小限制（{self.max_size_mb:g} MB），已中止下载")
                        try:
                            os.remove(file_path)
                        except OSError:
                            pass
                        return False
            return True
        except Exception as e:
            logger.error(f"文件下载异常: {traceback.format_exc()}")
            return False

    def _save_article_text(self, article_id: str, title: str, author: str, content: str) -> str:
        text = self._html_to_text(content)
        txt_path = os.path.join(self.download_dir, f"{self._safe_filename(title or 'article', 120)}.txt")
        with open(txt_path, "w", encoding="utf-8") as f:
            f.write(f"{title}\n作者：{author}\n链接：https://www.bilibili.com/read/cv{article_id}\n\n{text}")
        self.record_download("article", title, True, os.path.getsize(txt_path))
        return txt_path

    async def _handle_article(self, event, cv_id, allow_download: bool = True, deny_note: str = ""):
        article_id = cv_id[2:] if cv_id.lower().startswith("cv") else cv_id
        url = f"https://api.bilibili.com/x/article/view?id={article_id}"
        try:
            async def fetch():
                async with self.session.get(url, headers=self._bili_headers()) as resp:
                    return await resp.text()
            raw_text = await asyncio.wait_for(fetch(), timeout=10.0)
            data = json.loads(raw_text)
            d = data.get("data") or data.get("result")
            if data.get("code") != 0 or not d:
                logger.error(f"专栏 API 错误: code={data.get('code')}")
                yield event.plain_result("专栏获取失败，请查看控制台日志。")
                return
            info_text = (
                f"专栏：{d.get('title')}\n作者：{d.get('author', {}).get('name')}\n"
                f"摘要：{self._format_desc(d.get('summary'))}"
            )
            history_num = self._record_history(
                event,
                d.get("title") or f"cv{article_id}",
                f"https://www.bilibili.com/read/cv{article_id}",
                "article",
            )
            if not allow_download:
                pending_id = self._register_pending(event, {
                    "kind": "article",
                    "article_id": article_id,
                    "title": d.get("title") or "",
                    "author": d.get("author", {}).get("name") or "",
                    "content": d.get("content") or "",
                    "label": "正文",
                }, history_num=history_num)
                yield event.plain_result(f"{info_text}\n\n{self._pending_hint(pending_id, '正文')}")
                return
            txt_path = self._save_article_text(
                article_id,
                d.get("title") or "article",
                d.get("author", {}).get("name") or "",
                d.get("content") or "",
            )
            self._update_history_status(event, history_num, "已保存")
            # 标题、摘要与保存结果合成一条消息
            yield event.plain_result(f"{info_text}\n\n正文已保存至：{txt_path}")
        except Exception as e:
            logger.error(f"专栏处理异常: {traceback.format_exc()}")
            yield event.plain_result("专栏处理失败，请查看控制台日志。")

    async def _handle_opus(self, event, dynamic_id, allow_download: bool = True, deny_note: str = ""):
        url = f"https://api.bilibili.com/x/polymer/web-dynamic/v1/detail?timezone_offset=-480&id={dynamic_id}"
        try:
            async def fetch():
                async with self.session.get(url, headers=self._bili_headers()) as resp:
                    return await resp.text()
            raw_text = await asyncio.wait_for(fetch(), timeout=10.0)
            data = json.loads(raw_text)
            item = data.get("data", {}).get("item") if data.get("code") == 0 else None
            if not item:
                logger.error(f"动态 API 错误: raw={raw_text}")
                yield event.plain_result("动态获取失败，请查看控制台日志。")
                return
            major = item.get("modules", {}).get("module_dynamic", {}).get("major") or {}
            archive = major.get("archive")
            if archive and archive.get("bvid"):
                async for result in self._handle_video(
                    event, archive["bvid"], allow_download, deny_note
                ):
                    if result is not None:
                        yield result
                return
            text = item.get("modules", {}).get("module_dynamic", {}).get("desc", {}).get("text", "")
            images = [it.get("src") for it in (major.get("draw", {}) or {}).get("items", [])]
            history_num = self._record_history(
                event,
                text or f"动态 {dynamic_id}",
                f"https://t.bilibili.com/{dynamic_id}",
                "opus",
            )
            if not allow_download:
                # 解析仍然可用：只展示动态文字，不发送图片；缓存后可用指令发送
                pending_id = self._register_pending(event, {
                    "kind": "opus",
                    "text": text,
                    "images": images,
                    "label": "图片",
                }, history_num=history_num)
                card = self._result(
                    event,
                    f"动态内容：\n{text or '（无文字）'}\n\n"
                    + self._pending_hint(pending_id, "图片"),
                )
            else:
                # 文案与全部配图放进同一条消息，避免一张图一条消息
                card = self._result(event, f"动态内容：\n{text or '（无文字）'}", images=images)
            if card is not None:
                if allow_download:
                    self._update_history_status(event, history_num, "已发送")
                yield card
        except Exception as e:
            logger.error(f"动态处理异常: {traceback.format_exc()}")
            yield event.plain_result("动态处理失败，请查看控制台日志。")

    async def _handle_list(self, event, kind: str, list_id: str, mid: str = ""):
        if kind == "favlist":
            url = f"https://api.bilibili.com/x/v3/fav/resource/list?media_id={list_id}&pn=1&ps=20&platform=web"
        else:
            if not mid:
                yield event.plain_result("缺少 mid 参数。")
                return
            url = f"https://api.bilibili.com/x/polymer/web-space/seasons_archives_list?mid={mid}&season_id={list_id}&page_num=1&page_size=30"
        try:
            async def fetch():
                async with self.session.get(url, headers=self._bili_headers()) as resp:
                    return await resp.text()
            raw_text = await asyncio.wait_for(fetch(), timeout=10.0)
            data = json.loads(raw_text)
            d = data.get("data") or data.get("result")
            if data.get("code") != 0 or not d:
                logger.error(f"列表 API 错误: raw={raw_text}")
                yield event.plain_result("列表解析失败，请查看控制台日志。")
                return
            items = [m for m in (d.get("medias") or d.get("archives") or []) if m.get("bvid")]
            yield event.plain_result(f"共获取到 {len(items)} 个视频。\n如需下载，请单独发送 BV 号。")
        except Exception as e:
            logger.error(f"列表处理异常: {traceback.format_exc()}")
            yield event.plain_result("列表处理失败，请查看控制台日志。")

    async def terminate(self):
        await self.plugin_api.cancel_tasks()
        if self.session and not self.session.closed: await self.session.close()
        logger.info("视频下载插件已停止")
