from __future__ import annotations

import asyncio
import os
import platform
import shutil
import sys
import tarfile
import time
import zipfile
from pathlib import Path
from typing import List, Optional

import aiohttp

from astrbot.api import logger


class FFmpegMixin:
    """FFmpeg 探测、下载、校验与合并。"""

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

