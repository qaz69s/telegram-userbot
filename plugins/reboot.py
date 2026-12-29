"""
插件: reboot —— 发送 #reboot 远程重启 bot

自动检测运行模式：
  - systemd 模式：systemctl restart telegram-userbot
  - OpenRC  模式：rc-service telegram-userbot restart（Alpine）
  - screen  模式：screen 内直接退出，由 screen 命令重新拉起
  - 其他模式：提示不支持
"""
import asyncio
import json
import logging
import re
from pathlib import Path

from telethon import events

from core import sysenv
from core.plugin_base import BasePlugin

logger = logging.getLogger(__name__)

SERVICE      = sysenv.default_service_name()
PENDING_FILE = Path(__file__).resolve().parent.parent / "data" / "reboot_pending.json"

# 运行模式检测已移到 core.sysenv，保留旧名字兼容
_detect_mode = sysenv.detect_run_mode


async def _my_id(client) -> int | None:
    try:
        me = await client.get_me(input_peer=True)
        return getattr(me, "user_id", None)
    except Exception:
        return None


class RebootPlugin(BasePlugin):
    name        = "reboot"
    description = "#reboot 重启 bot（自动适配 systemd / OpenRC / screen）"
    version     = "1.4.0"

    async def on_startup(self):
        mode = _detect_mode()
        logger.info("[reboot] 插件就绪，运行模式: %s", mode)

        # 更新上次重启留下的提示消息为“已完成”
        if PENDING_FILE.exists():
            data = None
            try:
                data = json.loads(PENDING_FILE.read_text())
                owner = data.get("account_id")
                if owner is not None and owner != await _my_id(self.client):
                    data = None          # 不是本账号发出的提示，留给对应账号处理
                    return
                # 立即删除文件，防止多账号并发时重复处理（删除在下一个 await 之前，asyncio 单线程安全）
                PENDING_FILE.unlink(missing_ok=True)
                await self.client.edit_message(
                    data["chat_id"], data["msg_id"],
                    "重启完成。"
                )
                await asyncio.sleep(3)
                await self.client.delete_messages(data["chat_id"], data["msg_id"])
                logger.info("[reboot] 已更新并删除重启提示消息")
            except Exception as e:
                logger.warning("[reboot] 处理提示消息失败: %s", e)
                if data:
                    try:
                        await self.client.delete_messages(data["chat_id"], data["msg_id"])
                    except Exception:
                        pass

    async def setup(self):
        prefix = re.escape(self.config.get("CMD_PREFIX", "#"))

        @self.client.on(events.NewMessage(outgoing=True, pattern=rf"(?i)^{prefix}reboot$"))
        async def handler(event):
            try:
                await event.delete()
            except Exception as e:
                logger.warning("[reboot] 删除指令消息失败: %s", e)

            mode = _detect_mode()
            try:
                if mode in ("systemd", "openrc", "screen"):
                    await self._reboot(event.chat_id, mode)
                else:
                    await self.client.send_message(
                        event.chat_id,
                        "前台运行模式不支持 #reboot\n请改用 systemd / OpenRC / screen 模式"
                    )
            except Exception as e:
                logger.exception("[reboot] 重启失败: %s", e)
                PENDING_FILE.unlink(missing_ok=True)
                await self.client.send_message(event.chat_id, f"重启失败：{e}")

    # ── 重启（systemd / OpenRC / screen 统一走 sysenv.restart_self） ──

    async def _reboot(self, chat_id: int, mode: str):
        tip = await self.client.send_message(chat_id, "正在重启 Bot...")
        await self._save_pending(chat_id, tip.id)

        logger.info("[reboot] %s 模式，开始重启", mode)
        await asyncio.sleep(1)
        # 成功时本进程会被服务管理器杀掉 / 直接退出，通常不会返回
        ok, detail = await sysenv.restart_self(SERVICE, mode=mode)
        if not ok:
            logger.error("[reboot] 重启失败: %s", detail)
            PENDING_FILE.unlink(missing_ok=True)
            try:
                await tip.edit(f"重启失败：{detail[:500]}")
            except Exception:
                await self.client.send_message(chat_id, f"重启失败：{detail[:500]}")

    # ── 工具 ─────────────────────────────────────────────────

    async def _save_pending(self, chat_id: int, msg_id: int):
        PENDING_FILE.parent.mkdir(parents=True, exist_ok=True)
        PENDING_FILE.write_text(json.dumps({
            "chat_id": chat_id,
            "msg_id": msg_id,
            "account_id": await _my_id(self.client),
        }))
