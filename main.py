import re
import os
import platform
import time
import json
import asyncio
import tempfile
import aiohttp
import sys
import traceback
import zipfile
import tarfile
import shutil
from pathlib import Path
from typing import Optional, Dict, Any, List
from urllib.parse import urlparse, parse_qs

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import filter, AstrMessageEvent
from astrbot.api.star import Context, Star, register, StarTools
import astrbot.api.message_components as Comp

from .plugin_api import PluginAPI
from .ytdlp_downloader import (
    PLATFORM_LABELS,
    SUPPORTED_PLATFORM_TEXT,
    YtDlpError,
    detect_platform,
    extract_urls,
    is_short_link as is_ytdlp_short_link,
    is_supported_url as is_ytdlp_supported_url,
    normalize_url as normalize_ytdlp_url,
    probe as ytdlp_probe,
    download as ytdlp_download,
    ytdlp_available,
    ytdlp_version,
)

gk_art = r"""//       ________ __    _____    __                  __   _
//      / ____/ //_/   / ___/   / /_   __  __   ____/ /  (_)  ____
//     / / __/ ,<      \__ \   / __/  / / / /  / __  /  / /  / __ \
//    / /_/ / /| |    ___/ /  / /_   / /_/ /  / /_/ /  / /  / /_/ /
//    \____/_/ |_|   /____/   \__/   \__,_/   \__,_/  /_/   \____/
"""

logger.info(gk_art)


@register("astrbot_plugin_bili_downloader", "守禄",
          "B 站原生解析 + yt-dlp 多平台下载，支持视频/番剧/专栏/收藏夹/合集/动态与抖音等站点，多 Cookie 管理",
          "1.3.4",
          "https://github.com/shou-lu/SaveBili")
class SaveAnyBilibiliDownloader(Star):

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

    FFMPEG_MIRROR_CANDIDATES = [
        "https://raw.ihtw.moe/",
        "https://gh.zwy.one/",
        "https://gh.llkk.cc/",
        "https://ghfast.top/",
        "https://gh.h233.eu.org/",
        "https://gh-proxy.com/",
        "https://ghproxy.net/",
        "https://gh.xxooo.cf/",
        "https://ghfile.geekertao.top/",
        "https://ghproxy.cxkpro.top/",
        "https://git.yylx.win/",
        "https://cdn.crashmc.com/",
        "https://githubproxy.cc/",
    ]

    FFMPEG_CONNECT_TIMEOUT = 8
    FFMPEG_READ_TIMEOUT = 30
    FFMPEG_TOTAL_TIMEOUT = 90
    # 正常压缩包远大于该值；低于它说明拿到的是错误页或截断响应
    FFMPEG_MIN_ARCHIVE_SIZE = 1024 * 1024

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

    # ============ 数据目录 ============
    PLUGIN_DIR_NAME = "astrbot_plugin_bili_downloader"
    LEGACY_DIR_NAME = "saveany_bilibili_downloader"

    def _get_data_dir(self, context: Context) -> Path:
        """数据目录优先走官方 StarTools.get_data_dir()，并迁移旧版本目录。"""
        try:
            data_dir = Path(StarTools.get_data_dir(self.PLUGIN_DIR_NAME))
            self._migrate_legacy_data(data_dir, context)
            return data_dir
        except Exception as e:
            logger.warning(f"[路径] StarTools.get_data_dir() 不可用，回退到兼容探测: {e}")

        # 老版本 AstrBot / 非标准部署的兜底逻辑
        data_dir = self._legacy_data_dir(context)
        return data_dir

    def _migrate_legacy_data(self, target: Path, context: Context) -> None:
        """把旧版数据目录（saveany_bilibili_downloader）里的文件迁移一次。"""
        if (target / "cookies.json").exists():
            return
        try:
            legacy = self._legacy_data_dir(context, create=False)
        except Exception:
            return
        if legacy == target:
            return
        migrated = []
        for name in ("cookies.json", "plugin_config.json", "stats.json"):
            source = legacy / name
            if source.is_file():
                try:
                    shutil.copy2(source, target / name)
                    if name == "cookies.json" and os.name != "nt":
                        os.chmod(target / name, 0o600)
                    migrated.append(name)
                except Exception as e:
                    logger.warning(f"[路径] 迁移 {name} 失败: {e}")
        if migrated:
            logger.info(f"[路径] 已从旧目录迁移数据: {legacy} -> {target} ({', '.join(migrated)})")

    def _legacy_data_dir(self, context: Context, create: bool = True) -> Path:
        """旧版多候选路径探测（仅用于兼容与数据迁移）。"""
        PLUGIN_DIR_NAME = self.LEGACY_DIR_NAME

        # 1. 优先用 context 提供的官方方法
        for attr in ["get_plugin_data_dir", "get_data_dir"]:
            if hasattr(context, attr):
                try:
                    dir_path = getattr(context, attr)()
                    if dir_path:
                        p = Path(dir_path)
                        # 如果返回的就是插件专属目录，直接用
                        if p.name == PLUGIN_DIR_NAME:
                            return p
                        return p / PLUGIN_DIR_NAME
                except Exception as e:
                    logger.warning(f"[路径] context.{attr}() 调用失败: {e}")

        # 2. 遍历环境变量候选
        env_candidates = []
        for env_key in ("ASTRBOT_DATA_DIR", "ASTRBOT_ROOT", "ASTRBOT_HOME"):
            env_val = os.environ.get(env_key)
            if not env_val:
                continue
            base = Path(env_val)
            # 兼容：环境变量可能指向 AstrBot 根目录、data 目录、.astrbot 目录
            env_candidates.extend([
                base / "plugin_data" / PLUGIN_DIR_NAME,
                base / "data" / "plugin_data" / PLUGIN_DIR_NAME,
                base / ".astrbot" / "plugin_data" / PLUGIN_DIR_NAME,
                base / ".astrbot" / "data" / "plugin_data" / PLUGIN_DIR_NAME,
            ])

        # 3. 兜底候选：相对当前工作目录 & 用户主目录
        env_candidates.extend([
            Path.cwd() / "data" / "plugin_data" / PLUGIN_DIR_NAME,
            Path.cwd() / "plugin_data" / PLUGIN_DIR_NAME,
            Path.home() / ".astrbot" / "data" / "plugin_data" / PLUGIN_DIR_NAME,
            Path.home() / "AstrBot" / "data" / "plugin_data" / PLUGIN_DIR_NAME,
        ])

        # 依次尝试：能创建或已存在且是目录就返回
        first_error = None
        for cand in env_candidates:
            try:
                if cand.exists():
                    if cand.is_dir():
                        return cand
                    else:
                        # 存在但是文件 → 报错继续试下一个
                        logger.warning(f"[路径] {cand} 存在但不是目录，跳过")
                        continue
                if not create:
                    # 只做迁移检查时不创建目录
                    continue
                # 不存在：尝试递归创建（先测父目录是否能创建）
                cand.mkdir(parents=True, exist_ok=True)
                if cand.is_dir():
                    return cand
            except Exception as e:
                if first_error is None:
                    first_error = e
                continue

        if not create and env_candidates:
            # 不存在也返回首选路径，调用方据此判断是否需要迁移
            return env_candidates[0]

        # 4. 全部失败 → 抛出，让 __init__ 的 fallback 接住
        raise RuntimeError(f"无法确定插件数据目录，最后的错误: {first_error}")

    def _resolve_download_dir(self, value) -> str:
        """把配置里的下载目录解析成绝对路径。

        - 留空 → 插件数据目录下的 downloads
        - 相对路径 → 统一挂到插件数据目录下，避免跟随进程工作目录漂移
        - 绝对路径 / ~ 开头 → 原样展开
        """
        raw = str(value or "").strip()
        if not raw:
            return str(self.data_dir / "downloads")
        path = Path(raw).expanduser()
        if not path.is_absolute():
            path = self.data_dir / path
        return str(path)

    def _resolve_optional_path(self, value) -> str:
        """Cookies 文件等可选路径：相对路径基于插件数据目录。"""
        raw = str(value or "").strip()
        if not raw:
            return ""
        path = Path(raw).expanduser()
        if not path.is_absolute():
            path = self.data_dir / path
        return str(path)

    @staticmethod
    def _normalize_group_list(value) -> list:
        """把配置里的群号列表统一成去重后的字符串列表。

        兼容 list、逗号/换行/空格分隔的字符串，以及单个群号。
        """
        if value is None:
            return []
        if isinstance(value, str):
            parts = re.split(r"[\s,，;；]+", value)
        elif isinstance(value, (list, tuple, set)):
            parts = []
            for item in value:
                parts.extend(re.split(r"[\s,，;；]+", str(item)))
        else:
            parts = [str(value)]
        result = []
        for part in parts:
            part = str(part).strip()
            if part and part not in result:
                result.append(part)
        return result

    def is_download_allowed(self, event: AstrMessageEvent) -> bool:
        """判断当前会话是否允许下载并发送视频；解析不受此限制。"""
        try:
            group_id = str(event.get_group_id() or "").strip()
        except Exception:
            group_id = ""
        if not group_id:
            return bool(self.private_download_enabled)
        mode = (self.group_download_mode or "all").lower()
        listed = group_id in (self.group_download_list or [])
        if mode == "whitelist":
            return listed
        if mode == "blacklist":
            return not listed
        return True

    def is_auto_download_group(self, event: AstrMessageEvent) -> bool:
        """群是否在「无需 @/指令自动下载」白名单中。"""
        try:
            group_id = str(event.get_group_id() or "").strip()
        except Exception:
            group_id = ""
        return bool(group_id) and group_id in (self.auto_download_groups or [])

    @staticmethod
    def build_download_denied_note(parse_only: bool) -> str:
        if parse_only:
            return "已解析该链接（仅解析模式，未下载视频）。"
        return (
            "已解析该链接，但当前群聊未开启下载功能，未发送视频。\n"
            "如需下载：请在私聊中使用，或让管理员在插件配置中把本群加入下载白名单。"
        )

    # ============ 待下载缓存（先解析，后用指令下载） ============
    @staticmethod
    def _session_key(event: AstrMessageEvent) -> str:
        return str(
            getattr(event, "unified_msg_origin", None)
            or getattr(event, "session_id", "default")
        )

    def _cleanup_pending(self, session: str) -> None:
        now = time.time()
        items = [
            item for item in self._pending_downloads.get(session, [])
            if now - item.get("created", 0) <= self._pending_ttl
        ]
        self._pending_downloads[session] = items[-10:]

    def _register_pending(self, event: AstrMessageEvent, entry: dict, history_num: Optional[int] = None) -> str:
        session = self._session_key(event)
        self._cleanup_pending(session)
        if history_num is None:
            history_num = self._record_history(
                event,
                entry.get("title") or entry.get("name") or "未命名",
                entry.get("url") or "",
                entry.get("kind") or "",
            )
        pending_id = str(history_num)
        item = dict(entry)
        item.update({
            "id": pending_id,
            "num": history_num,
            "created": time.time(),
            "downloading": False,
        })
        items = self._pending_downloads.setdefault(session, [])
        items.append(item)
        if len(items) > 10:
            del items[:-10]
        return pending_id

    # ============ 解析历史（/list） ============
    def _cleanup_history(self, session: str) -> None:
        now = time.time()
        records = [
            rec for rec in self._history_records.get(session, [])
            if now - rec.get("created", 0) <= self._history_ttl
        ]
        self._history_records[session] = records[-20:]

    def _record_history(self, event: AstrMessageEvent, name: str, url: str, kind: str) -> int:
        session = self._session_key(event)
        self._cleanup_history(session)
        seq = int(self._history_seq.get(session, 0)) + 1
        self._history_seq[session] = seq
        record = {
            "num": seq,
            "name": re.sub(r"\s+", " ", str(name or "")).strip()[:80] or "未命名",
            "url": str(url or "").strip(),
            "kind": str(kind or ""),
            "status": "待下载",
            "created": time.time(),
        }
        history = self._history_records.setdefault(session, [])
        history.append(record)
        if len(history) > 20:
            del history[:-20]
        return seq

    def _find_history(self, event: AstrMessageEvent, number: int):
        session = self._session_key(event)
        self._cleanup_history(session)
        for record in self._history_records.get(session, []):
            if int(record.get("num", -1)) == number:
                return record
        return None

    def _update_history_status(self, event: AstrMessageEvent, number: int, status: str) -> None:
        record = self._find_history(event, number)
        if record is not None:
            record["status"] = status

    @staticmethod
    def _is_history_request(message: str) -> bool:
        text = (message or "").strip().strip("。.!！?？、,，")
        return bool(re.match(r"^/?(?:list|列表|历史|history)$", text, re.I))

    async def _handle_history(self, event: AstrMessageEvent):
        session = self._session_key(event)
        self._cleanup_history(session)
        records = self._history_records.get(session, [])
        if not records:
            yield event.plain_result("本会话还没有解析记录。")
            return
        lines = ["本会话解析历史："]
        for record in records:
            name = str(record.get("name") or "未命名")[:60]
            url = str(record.get("url") or "")
            status = str(record.get("status") or "已解析")
            if status == "待下载" and self._find_pending(event, int(record.get("num", 0))) is None:
                status = "已过期"
            if url:
                lines.append(f"{record.get('num')}. {name} + {url}（{status}）")
            else:
                lines.append(f"{record.get('num')}. {name}（{status}）")
        lines.append("发送 /get N 可下载标记为「待下载」的内容。")
        yield event.plain_result("\n".join(lines))

    @staticmethod
    def _pending_hint(number: str, label: str = "视频文件") -> str:
        return f"💡 回复「下载」或发送 /get {number} 可获取{label}\n发送 /list 查看解析历史"

    def _has_pending(self, event: AstrMessageEvent) -> bool:
        session = self._session_key(event)
        self._cleanup_pending(session)
        return bool(self._pending_downloads.get(session))

    def _find_pending(self, event: AstrMessageEvent, number: int):
        session = self._session_key(event)
        self._cleanup_pending(session)
        items = self._pending_downloads.get(session, [])
        if not items:
            return None
        if not number:
            return items[-1]
        for item in items:
            if int(item.get("num", -1)) == number:
                return item
        return None

    def _remove_pending(self, event: AstrMessageEvent, item) -> None:
        session = self._session_key(event)
        items = self._pending_downloads.get(session, [])
        self._pending_downloads[session] = [
            it for it in items if it is not item and it.get("id") != item.get("id")
        ]

    @staticmethod
    def _parse_pending_request(message: str) -> Optional[int]:
        """解析「下载」/「/get 1」/「/get」等请求，返回编号；0 表示最近一条。"""
        text = (message or "").strip()
        if not text:
            return None
        text = text.strip("。.!！?？、,，")
        match = re.match(r"^/?(?:get|获取|下载视频|下载吧|下载)\s*(\d+)?$", text, re.I)
        if match:
            return int(match.group(1)) if match.group(1) else 0
        return None

    @staticmethod
    def _generic_headers() -> dict:
        return {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                          "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        }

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

    def _load_plugin_config(self):
        cfg_file = self.data_dir / "plugin_config.json"
        if cfg_file.exists():
            try:
                data = json.loads(cfg_file.read_text(encoding="utf-8"))
                if "download_dir" in data:
                    self.download_dir = self._resolve_download_dir(data.get("download_dir"))
                if "max_size_mb" in data:
                    self.max_size_mb = float(data.get("max_size_mb"))
                if "quality" in data:
                    self.quality = int(data.get("quality"))
                if "ytdlp_enabled" in data:
                    self.ytdlp_enabled = bool(data.get("ytdlp_enabled"))
                if "ytdlp_proxy" in data:
                    self.ytdlp_proxy = str(data.get("ytdlp_proxy") or "").strip()
                if "ytdlp_cookie" in data:
                    self.ytdlp_cookie = str(data.get("ytdlp_cookie") or "").strip()
                if "ytdlp_cookiefile" in data:
                    self.ytdlp_cookiefile = str(data.get("ytdlp_cookiefile") or "").strip()
                if "ytdlp_allow_any_site" in data:
                    self.ytdlp_allow_any_site = bool(data.get("ytdlp_allow_any_site"))
                if "group_download_mode" in data:
                    self.group_download_mode = str(
                        data.get("group_download_mode") or "all"
                    ).lower()
                if "group_download_list" in data:
                    self.group_download_list = self._normalize_group_list(
                        data.get("group_download_list")
                    )
                if "private_download_enabled" in data:
                    self.private_download_enabled = bool(data.get("private_download_enabled"))
                if "parse_all_group_messages" in data:
                    self.parse_all_group_messages = bool(data.get("parse_all_group_messages"))
                if "parse_template" in data:
                    self.parse_template = str(data.get("parse_template") or "").strip()
                if "auto_download_groups" in data:
                    self.auto_download_groups = self._normalize_group_list(
                        data.get("auto_download_groups")
                    )
            except Exception as e:
                logger.error(f"加载插件本地配置失败: {e}")

    def _save_plugin_config(self):
        cfg_file = self.data_dir / "plugin_config.json"
        # 数据目录内的路径按相对形式保存，整体迁移 data 目录后仍可用
        try:
            stored_dir = str(Path(self.download_dir).relative_to(self.data_dir))
        except Exception:
            stored_dir = self.download_dir
        data = {
            "download_dir": stored_dir,
            "max_size_mb": self.max_size_mb,
            "quality": self.quality,
            "ytdlp_enabled": self.ytdlp_enabled,
            "ytdlp_proxy": self.ytdlp_proxy,
            "ytdlp_cookie": self.ytdlp_cookie,
            "ytdlp_cookiefile": self.ytdlp_cookiefile,
            "ytdlp_allow_any_site": self.ytdlp_allow_any_site,
            "group_download_mode": self.group_download_mode,
            "group_download_list": self.group_download_list,
            "private_download_enabled": self.private_download_enabled,
            "parse_all_group_messages": self.parse_all_group_messages,
            "parse_template": self.parse_template,
            "auto_download_groups": self.auto_download_groups,
        }
        try:
            tmp_file = cfg_file.with_name(cfg_file.name + ".tmp")
            tmp_file.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp_file, cfg_file)
            if os.name != "nt":
                # 配置里可能包含平台 Cookie
                os.chmod(cfg_file, 0o600)
        except Exception as e:
            logger.error(f"保存插件本地配置失败: {e}")

    def _load_cookies(self):
        cookie_file = self.data_dir / "cookies.json"
        if cookie_file.exists():
            try:
                data = json.loads(cookie_file.read_text(encoding="utf-8"))
                self.cookies = [item for item in data if isinstance(item, dict)] if isinstance(data, list) else []
            except Exception:
                self.cookies = []
            # 旧版本只有 B 站 Cookie，补上 platform 字段，兼容多平台
            changed = False
            for item in self.cookies:
                if isinstance(item, dict) and not item.get("platform"):
                    item["platform"] = "bilibili"
                    changed = True
            # 兼容从旧目录迁移过来的文件，统一收紧权限
            if os.name != "nt":
                try:
                    os.chmod(cookie_file, 0o600)
                except Exception:
                    pass
            if changed:
                self._save_cookies()
                return
        self._select_best_cookie()

    def _save_cookies(self):
        cookie_file = self.data_dir / "cookies.json"
        cookie_file.write_text(json.dumps(self.cookies, ensure_ascii=False, indent=2), encoding="utf-8")
        # Cookie 属于敏感凭据，POSIX 下收紧为仅属主可读写
        if os.name != "nt":
            try:
                os.chmod(cookie_file, 0o600)
            except Exception:
                pass
        self._select_best_cookie()

    def _select_best_cookie(self, platform: str = "bilibili") -> str:
        """按平台挑选优先级最高的启用 Cookie，并同步 B 站快捷字段。"""
        platform = (platform or "bilibili").lower()
        enabled = [
            c for c in self.cookies
            if c.get("enabled", True) and (c.get("platform") or "bilibili").lower() == platform
        ]
        enabled.sort(key=lambda x: x.get("priority", 100))
        cookie = enabled[0].get("cookie", "") if enabled else ""
        if platform == "bilibili":
            self.bilibili_cookie = cookie
        return cookie

    def get_platform_cookie(self, platform: str) -> str:
        """获取指定平台的 Cookie；B 站沿用原有缓存字段。"""
        if (platform or "bilibili").lower() == "bilibili":
            return self.bilibili_cookie
        return self._select_best_cookie(platform)

    # ============ 下载统计（供 WebUI 可视化） ============
    @staticmethod
    def _empty_stats() -> dict:
        return {
            "totals": {"count": 0, "success": 0, "failed": 0, "bytes": 0},
            "daily": {},
            "types": {},
            "platforms": {},
            "recent": [],
        }

    @staticmethod
    def _safe_int(value) -> int:
        try:
            return max(0, int(value))
        except (TypeError, ValueError):
            return 0

    def _load_stats(self) -> dict:
        """读取统计文件，并对缺字段 / 类型错误的旧数据做兜底归一化。"""
        stats_file = self.data_dir / "stats.json"
        result = self._empty_stats()
        if not stats_file.exists():
            return result
        try:
            data = json.loads(stats_file.read_text(encoding="utf-8"))
        except Exception as e:
            logger.error(f"加载统计数据失败: {e}")
            return result
        if not isinstance(data, dict):
            return result

        totals = data.get("totals")
        if isinstance(totals, dict):
            for key in result["totals"]:
                result["totals"][key] = self._safe_int(totals.get(key, 0))

        daily = data.get("daily")
        if isinstance(daily, dict):
            for day_key, bucket in daily.items():
                if not re.match(r"^\d{4}-\d{2}-\d{2}$", str(day_key)) or not isinstance(bucket, dict):
                    continue
                result["daily"][day_key] = {
                    "count": self._safe_int(bucket.get("count", 0)),
                    "success": self._safe_int(bucket.get("success", 0)),
                    "failed": self._safe_int(bucket.get("failed", 0)),
                    "bytes": self._safe_int(bucket.get("bytes", 0)),
                }

        types = data.get("types")
        if isinstance(types, dict):
            for key, count in types.items():
                value = self._safe_int(count)
                if value:
                    result["types"][str(key)] = value

        # 旧统计没有平台维度，按 B 站补默认值（插件此前只支持 B 站）
        platforms = data.get("platforms")
        if isinstance(platforms, dict):
            for key, count in platforms.items():
                value = self._safe_int(count)
                if value:
                    result["platforms"][str(key)] = value
        if not result["platforms"] and result["totals"].get("count"):
            result["platforms"]["bilibili"] = result["totals"]["count"]

        recent = data.get("recent")
        if isinstance(recent, list):
            for item in recent[:30]:
                if not isinstance(item, dict):
                    continue
                result["recent"].append({
                    "ts": self._safe_int(item.get("ts", 0)),
                    "type": str(item.get("type", "") or ""),
                    "platform": str(item.get("platform") or "bilibili"),
                    "title": str(item.get("title", "") or "")[:80],
                    "ok": bool(item.get("ok", False)),
                    "bytes": self._safe_int(item.get("bytes", 0)),
                })
        return result

    def _save_stats(self):
        try:
            stats_file = self.data_dir / "stats.json"
            tmp_file = stats_file.with_name(stats_file.name + ".tmp")
            tmp_file.write_text(json.dumps(self.stats, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp_file, stats_file)
        except Exception as e:
            logger.warning(f"保存统计数据失败: {e}")

    def record_download(self, kind: str, title: str, ok: bool, size: int = 0, platform: str = "bilibili"):
        """记录一次下载结果（失败也计数，便于在 WebUI 看成功率）。"""
        platform = (platform or "bilibili").lower()
        today = time.strftime("%Y-%m-%d")
        day = self.stats["daily"].setdefault(today, {"count": 0, "success": 0, "failed": 0, "bytes": 0})
        totals = self.stats["totals"]
        for bucket in (day, totals):
            bucket["count"] += 1
            bucket["success" if ok else "failed"] += 1
            if ok and size > 0:
                bucket["bytes"] += int(size)
        self.stats["types"][kind] = self.stats["types"].get(kind, 0) + 1
        self.stats["platforms"][platform] = self.stats["platforms"].get(platform, 0) + 1
        self.stats["recent"].insert(0, {
            "ts": int(time.time()),
            "type": kind,
            "platform": platform,
            "title": (title or "")[:80],
            "ok": bool(ok),
            "bytes": int(size) if ok else 0,
        })
        del self.stats["recent"][30:]
        # 只保留最近 60 天，避免统计文件无限增长
        cutoff = time.strftime("%Y-%m-%d", time.localtime(time.time() - 60 * 86400))
        for day_key in [k for k in self.stats["daily"] if k < cutoff]:
            self.stats["daily"].pop(day_key, None)
        self._save_stats()

    def build_stats(self) -> dict:
        totals = dict(self.stats["totals"])
        today = self.stats["daily"].get(
            time.strftime("%Y-%m-%d"), {"count": 0, "success": 0, "failed": 0, "bytes": 0}
        )
        days = []
        for offset in range(6, -1, -1):
            day_key = time.strftime("%Y-%m-%d", time.localtime(time.time() - offset * 86400))
            day = self.stats["daily"].get(day_key, {})
            days.append({
                "date": day_key,
                "label": day_key[5:],
                "count": day.get("count", 0),
                "success": day.get("success", 0),
                "failed": day.get("failed", 0),
                "bytes": day.get("bytes", 0),
            })
        return {
            "totals": totals,
            "today": today,
            "days": days,
            "types": self.stats["types"],
            "platforms": self.stats["platforms"],
            "recent": self.stats["recent"][:12],
            "success_rate": round(totals["success"] / totals["count"] * 100, 1) if totals["count"] else 0,
            "cookies": {
                "total": len(self.cookies),
                "enabled": sum(1 for c in self.cookies if c.get("enabled", True)),
                "platforms": {
                    key: sum(
                        1 for c in self.cookies
                        if c.get("enabled", True)
                        and (c.get("platform") or "bilibili").lower() == key
                    )
                    for key in {
                        (c.get("platform") or "bilibili").lower() for c in self.cookies
                    }
                },
            },
            "ffmpeg": self.ffmpeg_status,
            "ytdlp": self.ytdlp_status(),
        }

    # ============ FFmpeg 探测（多平台） ============
    # 服务环境（systemd / docker / nohup）的 PATH 常常被裁剪，只靠 which 会漏掉系统自带的 ffmpeg
    FFMPEG_COMMON_PATHS = {
        "nt": [
            r"C:\ffmpeg\bin\ffmpeg.exe",
            r"C:\Program Files\ffmpeg\bin\ffmpeg.exe",
            r"C:\Program Files (x86)\ffmpeg\bin\ffmpeg.exe",
        ],
        "posix": [
            "/usr/bin/ffmpeg",
            "/usr/local/bin/ffmpeg",
            "/bin/ffmpeg",
            "/snap/bin/ffmpeg",
            "/opt/homebrew/bin/ffmpeg",
            "/usr/local/opt/ffmpeg/bin/ffmpeg",
            "/opt/local/bin/ffmpeg",
            "/opt/ffmpeg/bin/ffmpeg",
        ],
    }

    @staticmethod
    def _platform_tag() -> str:
        if os.name == "nt":
            return "windows"
        if sys.platform == "darwin":
            return "darwin"
        if sys.platform.startswith("linux"):
            return "linux"
        return "unknown"

    @staticmethod
    async def _probe_ffmpeg(path: str) -> str:
        """真正执行一次 -version，返回版本行；不可用时返回空串。

        用 asyncio.create_subprocess_exec，避免同步 subprocess 阻塞事件循环。
        """
        proc = None
        try:
            proc = await asyncio.wait_for(
                asyncio.create_subprocess_exec(
                    path, "-version",
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                ),
                timeout=5,
            )
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=5)
        except Exception:
            if proc is not None:
                try:
                    proc.kill()
                except Exception:
                    pass
            return ""
        output = ((stdout or b"") + (stderr or b"")).decode("utf-8", "ignore")
        if proc.returncode != 0 or "ffmpeg version" not in output.lower():
            return ""
        return output.splitlines()[0].strip()[:120] if output.strip() else "ffmpeg"

    def _ffmpeg_candidates(self) -> List[str]:
        """按优先级列出候选：PATH → 常见安装路径 → 用户目录 → 插件目录。"""
        exe = "ffmpeg.exe" if os.name == "nt" else "ffmpeg"
        candidates = []
        for name in ("ffmpeg", exe):
            found = shutil.which(name)
            if found:
                candidates.append(found)
        candidates.extend(self.FFMPEG_COMMON_PATHS["nt" if os.name == "nt" else "posix"])
        candidates.append(str(Path.home() / ".local" / "bin" / exe))
        if os.name == "nt":
            local_appdata = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
            candidates.append(str(Path(local_appdata) / "Microsoft" / "WinGet" / "Links" / exe))
        candidates.append(str(self.data_dir / "bin" / exe))

        result = []
        for path in candidates:
            if path and path not in result:
                result.append(path)
        return result

    async def _detect_ffmpeg(self) -> bool:
        """探测可用的 ffmpeg：系统自带优先，其次插件目录下的二进制。"""
        for path in self._ffmpeg_candidates():
            try:
                if not os.path.isfile(path):
                    continue
            except OSError:
                continue
            if os.name != "nt":
                # 静态下载的二进制可能缺少执行位
                try:
                    os.chmod(path, 0o755)
                except Exception:
                    pass
            version = await self._probe_ffmpeg(path)
            if not version:
                continue
            self.ffmpeg_path = path
            source = "插件目录下的" if str(path).startswith(str(self.data_dir)) else "系统自带的"
            self.ffmpeg_status = {
                "status": "ready",
                "message": f"已检测到{source} FFmpeg",
                "path": path,
                "version": version,
                "platform": self._platform_tag(),
            }
            logger.info(f"[FFmpeg] 已检测到: {path} ({version})")
            return True

        self.ffmpeg_path = None
        self.ffmpeg_status = {
            "status": "idle",
            "message": "未检测到 FFmpeg，可点击下方按钮下载，或用系统包管理器安装",
            "path": "",
            "version": "",
            "platform": self._platform_tag(),
        }
        return False

    async def initialize(self):
        timeout = aiohttp.ClientTimeout(total=30, connect=10, sock_read=15)
        self.session = aiohttp.ClientSession(timeout=timeout)
        try:
            os.makedirs(self.download_dir, exist_ok=True)
        except Exception as e:
            logger.warning(f"[初始化] 创建下载目录失败: {e}")
        self.plugin_api.register(self.context)
        logger.info(
            f"视频下载插件已启动 (1.3.4) 下载目录: {self.download_dir} | "
            f"yt-dlp: {ytdlp_version() or '未安装'}"
        )
        # 探测是全异步的（create_subprocess_exec），不会阻塞事件循环
        await self._detect_ffmpeg()

    async def trigger_ffmpeg_download(self):
        if self.ffmpeg_status["status"] == "downloading":
            return
        self.ffmpeg_status = {"status": "downloading", "message": "正在下载 FFmpeg，请耐心等待..."}

        async def download_task():
            try:
                bin_dir = self.data_dir / "bin"
                bin_dir.mkdir(parents=True, exist_ok=True)

                plat = self._platform_tag()
                machine = platform.machine().lower()
                if plat == "windows":
                    github_url = "https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-win64-gpl.zip"
                    temp_file = self.data_dir / "ffmpeg_temp.zip"
                    target_name = "ffmpeg.exe"
                    extract_func = self._extract_zip
                elif plat == "linux":
                    arch = "linuxarm64" if machine in ("aarch64", "arm64") else "linux64"
                    github_url = (
                        "https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/"
                        f"ffmpeg-master-latest-{arch}-gpl.tar.xz"
                    )
                    temp_file = self.data_dir / "ffmpeg_temp.tar.xz"
                    target_name = "ffmpeg"
                    extract_func = self._extract_tar
                else:
                    raise Exception(
                        "当前系统不支持自动下载 FFmpeg：macOS 请用 brew install ffmpeg，"
                        "其他系统请用系统包管理器安装后再点“重新检测”"
                    )

                # 官方源优先，失败后再走镜像；镜像仅作为网络受限时的备用通道
                sources = [""] + list(self.FFMPEG_MIRROR_CANDIDATES)
                total_sources = len(sources)
                last_error = None

                for idx, mirror in enumerate(sources, start=1):
                    full_url = github_url if not mirror else mirror + github_url
                    source_label = mirror or "GitHub 官方源"
                    self.ffmpeg_status = {
                        "status": "downloading",
                        "message": f"[{idx}/{total_sources}] 正在通过 {source_label} 下载..."
                    }
                    logger.info(f"[FFmpeg] [{idx}/{total_sources}] 尝试来源: {source_label}")
                    start_time = time.time()
                    try:
                        await asyncio.wait_for(
                            self._download_file_async(full_url, temp_file),
                            timeout=self.FFMPEG_TOTAL_TIMEOUT,
                        )
                        # 拒绝空包 / 错误页 / 被截断的响应，避免把垃圾数据当二进制执行
                        size = temp_file.stat().st_size if temp_file.exists() else 0
                        if size < self.FFMPEG_MIN_ARCHIVE_SIZE:
                            raise Exception(f"下载内容异常（仅 {size} 字节）")
                        elapsed = time.time() - start_time
                        logger.info(f"[FFmpeg] {source_label} 下载成功 ({elapsed:.1f}s, {size / 1048576:.1f} MB)")
                        break
                    except asyncio.TimeoutError:
                        elapsed = time.time() - start_time
                        last_error = f"超时 ({elapsed:.1f}s)"
                        logger.warning(f"[FFmpeg] {source_label} 超时，切换下一个")
                    except Exception as e:
                        last_error = str(e)
                        logger.warning(f"[FFmpeg] {source_label} 失败: {e}")
                    if temp_file.exists():
                        try:
                            temp_file.unlink()
                        except Exception:
                            pass
                else:
                    raise Exception(f"所有来源均失败: {last_error}")

                # 解压前后各校验一次：压缩包结构完整 + 二进制可正常执行
                target_path = bin_dir / target_name
                await asyncio.to_thread(extract_func, temp_file, bin_dir, target_name)
                if os.name != 'nt':
                    try:
                        os.chmod(target_path, 0o755)
                    except Exception:
                        pass
                if not target_path.exists():
                    raise Exception("解压完成但未找到可执行文件")
                if not await self._verify_ffmpeg_binary(str(target_path)):
                    try:
                        target_path.unlink()
                    except Exception:
                        pass
                    raise Exception("FFmpeg 校验失败（文件无法执行或内容不完整）")
                if not await self._detect_ffmpeg():
                    raise Exception("FFmpeg 校验通过但未能加载")
                logger.info("[FFmpeg] 二进制校验通过")
            except Exception as e:
                logger.error(f"FFmpeg 下载失败: {e}")
                self.ffmpeg_status = {"status": "error", "message": f"下载失败: {str(e)}"}
                for leftover in (self.data_dir / "ffmpeg_temp.zip", self.data_dir / "ffmpeg_temp.tar.xz"):
                    try:
                        if leftover.exists():
                            leftover.unlink()
                    except Exception:
                        pass

        asyncio.create_task(download_task())

    async def _download_file_async(self, url, dest):
        timeout = aiohttp.ClientTimeout(total=None, connect=self.FFMPEG_CONNECT_TIMEOUT, sock_read=self.FFMPEG_READ_TIMEOUT)
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Accept": "*/*",
        }
        async with aiohttp.ClientSession(timeout=timeout, headers=headers) as session:
            async with session.get(url, allow_redirects=True) as resp:
                if resp.status != 200:
                    raise Exception(f"HTTP {resp.status}")
                with open(dest, 'wb') as f:
                    async for chunk in resp.content.iter_chunked(1024 * 1024):
                        f.write(chunk)

    def _extract_zip(self, temp_file, dest_dir, target_name):
        with zipfile.ZipFile(temp_file, 'r') as z:
            # CRC 校验，避免使用下载过程中损坏或被替换的压缩包
            if z.testzip() is not None:
                raise RuntimeError("ZIP 压缩包 CRC 校验失败")
            for filename in z.namelist():
                # 只取 basename，不按归档内路径落盘，杜绝路径穿越
                if os.path.basename(filename) == target_name:
                    with z.open(filename) as source, open(dest_dir / target_name, 'wb') as target:
                        shutil.copyfileobj(source, target)
                    break
            else:
                raise RuntimeError(f"压缩包中未找到 {target_name}")
        try:
            os.remove(temp_file)
        except Exception:
            pass

    def _extract_tar(self, temp_file, dest_dir, target_name):
        with tarfile.open(temp_file, "r:xz") as tar:
            for member in tar.getmembers():
                # 用 extractfile 读取流后写到固定目标名，不调用 tar.extract，
                # 因而归档内的路径/符号链接既不会被创建也不会影响目标位置
                if member.isfile() and os.path.basename(member.name) == target_name:
                    source = tar.extractfile(member)
                    if source is None:
                        raise RuntimeError(f"无法读取归档成员 {member.name}")
                    with source, open(dest_dir / target_name, 'wb') as target:
                        shutil.copyfileobj(source, target)
                    break
            else:
                raise RuntimeError(f"压缩包中未找到 {target_name}")
        try:
            os.remove(temp_file)
        except Exception:
            pass

    async def _verify_ffmpeg_binary(self, ffmpeg_path: Optional[str]) -> bool:
        """实际执行一次 `ffmpeg -version`，确认文件是可用且完整的 ffmpeg。"""
        if not ffmpeg_path:
            return False
        return bool(await self._probe_ffmpeg(ffmpeg_path))

    async def _merge_with_ffmpeg(self, video_path: Path, audio_path: Path, output_path: Path):
        ffmpeg = await self.find_ffmpeg()
        if not ffmpeg:
            raise RuntimeError("未找到 FFmpeg。请在 WebUI 点击按钮下载，或用系统包管理器安装后重新检测。")
        cmd = [ffmpeg, "-y", "-i", str(video_path), "-i", str(audio_path), "-c", "copy", "-map", "0:v:0", "-map", "1:a:0", "-movflags", "+faststart", str(output_path)]
        proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        _, stderr = await proc.communicate()
        if proc.returncode != 0:
            err = stderr.decode("utf-8", errors="ignore")[-800:]
            raise RuntimeError(f"FFmpeg 合并失败：{err}")

    async def find_ffmpeg(self) -> Optional[str]:
        if not self.ffmpeg_path:
            # 用户可能在运行期间才装好 ffmpeg，这里自愈一次
            await self._detect_ffmpeg()
        return self.ffmpeg_path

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

    def _bili_headers(self, referer: str = "https://www.bilibili.com/") -> dict:
        h = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36", "Referer": referer}
        if self.bilibili_cookie:
            h["Cookie"] = self.bilibili_cookie
        return h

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

    async def get_bilibili_video_info(self, bvid: str) -> dict:
        api_url = f"https://api.bilibili.com/x/web-interface/view?{'aid' if bvid.lower().startswith('av') else 'bvid'}={bvid[2:] if bvid.lower().startswith('av') else bvid}"
        try:
            async def fetch():
                async with self.session.get(api_url, headers=self._bili_headers()) as resp:
                    return resp.status, await resp.text()
            status, raw_text = await asyncio.wait_for(fetch(), timeout=10.0)
            data = json.loads(raw_text)
            if data.get("code") != 0:
                logger.error(f"视频 API 返回错误: {data.get('message')}")
                return None
            vd = data.get("data") or data.get("result")
            if not vd:
                logger.error(f"视频 API 缺少 data 字段")
                return None
            return {"bvid": vd.get("bvid"), "aid": vd.get("aid"), "cid": vd.get("cid"), "title": vd.get("title"), "desc": vd.get("desc"), "pic": vd.get("pic"), "owner": vd.get("owner", {}).get("name"), "stat": vd.get("stat", {}), "duration": vd.get("duration"), "pubdate": vd.get("pubdate")}
        except Exception as e:
            logger.error(f"视频解析异常: {traceback.format_exc()}")
            return None

    async def get_bangumi_info(self, ep_or_ss: str) -> dict:
        url = f"https://api.bilibili.com/pgc/view/web/season?{'ep_id' if ep_or_ss.startswith('ep') else 'season_id'}={ep_or_ss[2:]}"
        referer = f"https://www.bilibili.com/bangumi/play/{ep_or_ss}"
        headers = self._bili_headers(referer=referer)
        try:
            async def fetch():
                async with self.session.get(url, headers=headers) as resp:
                    return resp.status, await resp.text()
            status, raw_text = await asyncio.wait_for(fetch(), timeout=10.0)
            data = json.loads(raw_text)
            if data.get("code") != 0:
                logger.error(f"番剧 API 返回错误: code={data.get('code')}, message={data.get('message')}")
                return None
            d = data.get("data") or data.get("result")
            if not d:
                logger.error(f"番剧 API 缺少 data 字段")
                return None
            raw_eps = d.get("episodes") or []
            for section in d.get("section", []) or []:
                raw_eps.extend(section.get("episodes") or [])
            episodes = []
            for ep in raw_eps:
                episodes.append({
                    "ep_id": ep.get("id"), "cid": ep.get("cid"), "aid": ep.get("aid", 0),
                    "title": ep.get("share_copy") or ep.get("long_title") or ep.get("title", ""),
                    "index": ep.get("title", ""),
                })
            return {"title": d.get("title", ""), "cover": d.get("cover", ""), "desc": d.get("evaluate", ""), "episodes": episodes}
        except Exception as e:
            logger.error(f"番剧解析异常: {traceback.format_exc()}")
            return None

    async def get_bangumi_playurl(self, ep_id: int, cid: int) -> dict:
        url = f"https://api.bilibili.com/pgc/player/web/playurl?ep_id={ep_id}&cid={cid}&qn={self.quality}&fnval=4048&fourk=1&otype=json"
        headers = self._bili_headers(referer=f"https://www.bilibili.com/bangumi/play/ep{ep_id}")
        try:
            async def fetch():
                async with self.session.get(url, headers=headers) as resp:
                    return resp.status, await resp.text()
            status, raw_text = await asyncio.wait_for(fetch(), timeout=10.0)
            data = json.loads(raw_text)
            if data.get("code") != 0:
                logger.error(f"番剧 playurl 返回错误: code={data.get('code')}, message={data.get('message')}")
                return None
            d = data.get("data") or data.get("result")
            if not d:
                logger.error(f"番剧 playurl 缺少 data 或 result 字段")
                return None

            result = {"video_url": None, "audio_url": None}
            if d.get("dash"):
                videos = d["dash"].get("video", [])
                audios = d["dash"].get("audio", [])
                if videos:
                    videos.sort(key=lambda v: v.get("id", 0), reverse=True)
                    result["video_url"] = videos[0].get("baseUrl")
                if audios:
                    audios.sort(key=lambda a: a.get("bandwidth", 0), reverse=True)
                    result["audio_url"] = audios[0].get("baseUrl")
                return result if result["video_url"] else None
            if d.get("durl"):
                result["video_url"] = d["durl"][0].get("url")
                return result
            return None
        except Exception as e:
            logger.error(f"番剧 playurl 请求异常: {traceback.format_exc()}")
            return None

    async def get_download_url(self, bvid: str, aid: int, cid: int) -> str:
        url = f"https://api.bilibili.com/x/player/playurl?avid={aid}&cid={cid}&qn={self.quality}&otype=json&platform=html5&fnver=0&fnval=1"
        try:
            async def fetch():
                async with self.session.get(url, headers=self._bili_headers()) as resp:
                    return await resp.text()
            raw_text = await asyncio.wait_for(fetch(), timeout=10.0)
            data = json.loads(raw_text)
            if data.get("code") == 0:
                d = data.get("data") or data.get("result")
                if d and d.get("durl"):
                    return d["durl"][0]["url"]
        except Exception: pass
        for api in ["https://api.injahow.cn/bparse/", "https://jx.jsonplayer.com/player/"]:
            try:
                async def fetch_parse():
                    async with self.session.get(f"{api}?bv={bvid}&q={self.quality}") as resp:
                        return await resp.text()
                raw_text = await asyncio.wait_for(fetch_parse(), timeout=10.0)
                data = json.loads(raw_text)
                if data.get("url"): return data["url"]
                if data.get("data", {}).get("url"): return data["data"]["url"]
            except Exception: continue
        return None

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

    def _html_to_text(self, html: str) -> str:
        if not html: return ""
        html = re.sub(r'<[^>]+>', '', re.sub(r'<img[^>]*>', '[图片]', re.sub(r'</h[1-6]>', '\n\n', re.sub(r'<br\s*/?>', '\n', re.sub(r'</p>', '\n\n', html, flags=re.I), flags=re.I), flags=re.I), flags=re.I))
        return re.sub(r'\n{3,}', '\n\n', html.replace("&nbsp;", " ").replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&").replace("&quot;", '"').replace("&#39;", "'")).strip()

    async def terminate(self):
        await self.plugin_api.cancel_tasks()
        if self.session and not self.session.closed: await self.session.close()
        logger.info("视频下载插件已停止")
