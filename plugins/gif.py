"""
插件: gif —— 将 GIF/视频转换为循环播放的 GIF 动图

用法:
  回复一条含 GIF/视频的消息，然后发送 #gif

依赖: ffmpeg（缺失时自动用系统包管理器安装：apk / apt-get / dnf / pacman）
"""
import asyncio
import logging
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from telethon import events
from telethon.tl.types import MessageMediaDocument, DocumentAttributeVideo

from core import sysenv
from core.plugin_base import BasePlugin

logger = logging.getLogger(__name__)

_MAX_FILE_SIZE = 50 * 1024 * 1024   # 50MB
_MAX_DURATION = 30                  # 30秒，超过自动截取前30秒
_MAX_RES = 512                      # 输出最大边长


class GifPlugin(BasePlugin):
    name = "gif"
    description = "#gif 将回复的 GIF/视频转换为循环播放的 GIF 动图"
    version = "1.3.0"

    async def on_startup(self):
        # 确保 ffmpeg 可用（缺失时自动安装；pkg_install 是同步阻塞调用，放到线程中执行）
        ok = await asyncio.to_thread(self._ensure_ffmpeg)
        if ok:
            logger.info("[gif] ffmpeg 就绪")
        else:
            logger.warning("[gif] ffmpeg 不可用，首次使用 #gif 时会再次尝试安装")

        logger.info("[gif] 插件就绪")

    @staticmethod
    def _ensure_ffmpeg() -> bool:
        """确保 ffmpeg 可用；缺失时用系统包管理器自动安装（Alpine/Debian/RHEL/Arch 通用）"""
        if shutil.which("ffmpeg"):
            return True
        logger.warning("[gif] 未检测到 ffmpeg，尝试自动安装...")
        try:
            ok, out = sysenv.pkg_install("ffmpeg")
            if not ok:
                logger.error("[gif] ffmpeg 自动安装失败: %s", out)
                return False
        except Exception as e:
            logger.error("[gif] ffmpeg 自动安装异常: %s", e)
            return False
        if shutil.which("ffmpeg"):
            logger.info("[gif] ffmpeg 自动安装成功")
            return True
        logger.warning("[gif] ffmpeg 安装后仍不可用")
        return False

    async def setup(self):
        prefix = re.escape(self.config.get("CMD_PREFIX", "#"))

        @self.client.on(events.NewMessage(
            outgoing=True,
            pattern=rf"(?i)^{prefix}gif(\s+.*)?$",
        ))
        async def cmd_handler(event):
            raw_args = (event.pattern_match.group(1) or "").strip().lower()

            try:
                await event.delete()
            except Exception:
                pass

            # ── help ──
            if raw_args in ("help", "h"):
                tip = await self.client.send_message(
                    event.chat_id,
                    "用法：回复一条 GIF/视频消息，然后发送 #gif，转换为循环播放的 GIF 动图\n"
                    "限制：≤ 50MB，超过 30 秒自动截取，自动缩放至 512x512"
                )
                await asyncio.sleep(8)
                try:
                    await tip.delete()
                except Exception:
                    pass
                return

            # ── 必须是回复消息 ──
            if not event.is_reply:
                tip = await self.client.send_message(
                    event.chat_id, "请回复一条 GIF 或视频消息后再使用 #gif"
                )
                await asyncio.sleep(5)
                try:
                    await tip.delete()
                except Exception:
                    pass
                return

            try:
                replied = await event.get_reply_message()
            except Exception as e:
                logger.warning("[gif] 获取回复消息失败: %s", e)
                replied = None

            # 检查是否有媒体（被回复的消息可能已删除）
            media = getattr(replied, "media", None) if replied else None
            if not media or not isinstance(media, MessageMediaDocument):
                tip = await self.client.send_message(
                    event.chat_id, "回复的消息不是 GIF/视频"
                )
                await asyncio.sleep(4)
                try:
                    await tip.delete()
                except Exception:
                    pass
                return

            doc = media.document
            if doc is None:
                tip = await self.client.send_message(
                    event.chat_id, "回复的消息不是 GIF/视频"
                )
                await asyncio.sleep(4)
                try:
                    await tip.delete()
                except Exception:
                    pass
                return
            mime = (doc.mime_type or "").lower()
            is_video = mime.startswith("video/") or mime == "image/gif"

            if not is_video:
                tip = await self.client.send_message(
                    event.chat_id, "不支持的文件格式，请回复 GIF 或视频"
                )
                await asyncio.sleep(4)
                try:
                    await tip.delete()
                except Exception:
                    pass
                return

            # 检查大小
            if (doc.size or 0) > _MAX_FILE_SIZE:
                mb = doc.size / 1024 / 1024
                tip = await self.client.send_message(
                    event.chat_id, f"文件过大（{mb:.0f}MB），最大支持 50MB"
                )
                await asyncio.sleep(5)
                try:
                    await tip.delete()
                except Exception:
                    pass
                return

            # 确保 ffmpeg 可用（缺失时自动安装，兜底启动时的检测）
            if not shutil.which("ffmpeg"):
                tip = await self.client.send_message(
                    event.chat_id, "服务器缺少 ffmpeg，正在自动安装，请稍候..."
                )
                ok = await asyncio.to_thread(self._ensure_ffmpeg)
                try:
                    await tip.delete()
                except Exception:
                    pass
                if not ok:
                    tip = await self.client.send_message(
                        event.chat_id,
                        f"ffmpeg 自动安装失败，请手动在服务器执行：{sysenv.install_hint('ffmpeg')}",
                    )
                    await asyncio.sleep(8)
                    try:
                        await tip.delete()
                    except Exception:
                        pass
                    return

            # 下载并转换
            msg = await self.client.send_message(event.chat_id, "正在转换...")

            try:
                await self._convert_and_send(replied, event.chat_id, msg)
            except Exception as e:
                logger.error("[gif] 转换失败: %s", e)
                try:
                    await msg.edit(f"转换失败：{e}")
                    await asyncio.sleep(6)
                    await msg.delete()
                except Exception:
                    pass

    async def _convert_and_send(self, replied, chat_id: int, status_msg):
        """下载 → 转换 → 发送（临时目录在 finally 中清理）"""
        tmp_dir = Path(tempfile.mkdtemp(prefix="gif_"))
        try:
            input_path = str(tmp_dir / "input")
            output_path = str(tmp_dir / "output.gif")

            # 下载 —— 必须捕获返回值作为实际路径！
            # download_media(file=...) 不保证按指定路径写入（Telethon 可能追加扩展名）
            await status_msg.edit("正在下载...")
            actual_path = await self.client.download_media(replied, file=input_path)
            if not actual_path:
                raise Exception("下载失败")
            input_path = str(actual_path)
            logger.info("[gif] 已下载到 %s", input_path)

            # 检查时长（视频才有时长属性）；超过上限自动截取前 _MAX_DURATION 秒
            dur = None
            for attr in replied.media.document.attributes:
                if isinstance(attr, DocumentAttributeVideo):
                    dur = attr.duration
                    break
            if dur and dur > _MAX_DURATION:
                await status_msg.edit(f"视频较长（{dur:.0f}秒），自动截取前 {_MAX_DURATION} 秒...")
                dur = _MAX_DURATION

            # FFmpeg 转换
            await status_msg.edit("正在转换为 GIF...")
            await asyncio.to_thread(self._ffmpeg_convert, input_path, output_path, dur)

            # 文件大小检查
            out_size = Path(output_path).stat().st_size
            if out_size > _MAX_FILE_SIZE:
                # 降低质量重试
                await status_msg.edit("文件过大，降低质量重试...")
                await asyncio.to_thread(self._ffmpeg_convert, input_path, output_path, dur, 10)
                out_size = Path(output_path).stat().st_size
                if out_size > _MAX_FILE_SIZE:
                    raise Exception("压缩后仍超过 50MB，请使用更短的视频")

            # 发送 GIF 动图
            await status_msg.edit("正在发送 GIF...")
            try:
                # 用 send_file 发送 GIF（image/gif 客户端自动循环播放）
                await self.client.send_file(
                    chat_id,
                    file=output_path,
                    mime_type="image/gif",
                    force_document=False,
                )
            except Exception as e:
                logger.warning("[gif] 发送 GIF 失败，尝试以文档发送: %s", e)
                await self.client.send_file(
                    chat_id,
                    file=output_path,
                    force_document=True,
                )

            try:
                await status_msg.delete()
            except Exception:
                pass
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    @staticmethod
    def _ffmpeg_convert(input_path: str, output_path: str, duration: int = None, fps: int = 15):
        """用 FFmpeg 转成循环 GIF 动图（palette 调色板防色带）"""
        # scale 缩到 512 内 + pad 补黑边 + 限帧率 + 256 色 palette 量化
        vf = (
            f"scale='min({_MAX_RES},iw)':'min({_MAX_RES},ih)':force_original_aspect_ratio=decrease,"
            f"pad={_MAX_RES}:{_MAX_RES}:(ow-iw)/2:(oh-ih)/2:color=black,"
            f"fps={fps},split[a][b];[a]palettegen=max_colors=256[p];[b][p]paletteuse=dither=bayer"
        )
        cmd = ["ffmpeg", "-y"]
        if duration:
            # -t 放在 -i 之前作为输入选项：只读取前 N 秒，避免解码整段视频
            cmd += ["-t", str(duration)]
        cmd += [
            "-i", input_path,
            "-vf", vf,
            "-loop", "0",          # 无限循环
            "-an",                 # 去音频
            output_path,
        ]

        try:
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        except FileNotFoundError:
            raise Exception(f"服务器未安装 ffmpeg（自动安装失败），请手动执行：{sysenv.install_hint('ffmpeg')}")
        except subprocess.TimeoutExpired:
            raise Exception("FFmpeg 转换超时（>120s）")
        if result.returncode != 0:
            err_msg = result.stderr.strip()
            # 移除 FFmpeg 版本标题
            lines = [
                ln for ln in err_msg.split(chr(10))
                if not ln.startswith(("ffmpeg", "  built", "  config", "  lib"))
            ]
            actual_err = chr(10).join(lines)[:500]
            raise Exception(f"FFmpeg 错误: {actual_err or err_msg[:200]}")
        if not Path(output_path).exists():
            raise Exception("FFmpeg 未生成输出文件")

