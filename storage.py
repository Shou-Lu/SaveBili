from __future__ import annotations

import json
import os
import re
import shutil
import time
from pathlib import Path
from typing import Optional

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent
from astrbot.api.star import StarTools


class StorageMixin:
    """数据目录、配置、Cookie、统计与解析历史/待下载缓存。"""

    # ============ 数据目录 ============
    PLUGIN_DIR_NAME = "astrbot_plugin_savebili_download"
    PREVIOUS_DIR_NAME = "astrbot_plugin_bili_downloader"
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
        """把旧版数据目录里的文件迁移一次。

        依次尝试上一版插件目录（astrbot_plugin_bili_downloader）和更早的
        saveany_bilibili_downloader，保证改名后 Cookie 与配置不丢失。
        """
        if (target / "cookies.json").exists():
            return
        sources = []
        try:
            sources.append(Path(StarTools.get_data_dir(self.PREVIOUS_DIR_NAME)))
        except Exception as e:
            logger.warning(f"[路径] 定位上一版数据目录失败: {e}")
        try:
            sources.append(self._legacy_data_dir(context, create=False))
        except Exception:
            pass
        target.mkdir(parents=True, exist_ok=True)
        for legacy in sources:
            if legacy == target or not legacy.is_dir():
                continue
            migrated = []
            for name in ("cookies.json", "plugin_config.json", "stats.json"):
                source = legacy / name
                dest = target / name
                if not source.is_file() or dest.exists():
                    continue
                try:
                    shutil.copy2(source, dest)
                    if name == "cookies.json" and os.name != "nt":
                        os.chmod(dest, 0o600)
                    migrated.append(name)
                except Exception as e:
                    logger.warning(f"[路径] 迁移 {name} 失败: {e}")
            if migrated:
                logger.info(f"[路径] 已从旧目录迁移数据: {legacy} -> {target} ({', '.join(migrated)})")
                return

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
