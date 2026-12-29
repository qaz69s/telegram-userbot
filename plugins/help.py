"""
插件: help —— 显示所有已安装插件的帮助信息

用法:
  #help     —— 列出全部插件名称与描述
"""
import asyncio
import logging
import re

from telethon import events

from core.plugin_base import BasePlugin
from core.plugin_manager import get_manager

logger = logging.getLogger(__name__)


class HelpPlugin(BasePlugin):
    name        = "help"
    description = "#help 显示所有已安装插件的帮助信息"
    version     = "1.0.0"

    async def on_startup(self):
        logger.info("[help] 插件就绪")

    async def setup(self):
        prefix = re.escape(self.config.get("CMD_PREFIX", "#"))
        actual_prefix = self.config.get("CMD_PREFIX", "#")

        @self.client.on(events.NewMessage(
            outgoing=True,
            pattern=rf"(?i)^{prefix}help$",
        ))
        async def cmd_handler(event):
            await event.delete()

            plugins = self._scan_plugins()
            if not plugins:
                tip = await self.client.send_message(event.chat_id, "未找到任何插件。")
                await asyncio.sleep(4)
                try:
                    await tip.delete()
                except Exception:
                    pass
                return

            total = len(plugins)
            lines = [f"**插件列表**  _{total} 个已安装_\n"]
            for name, desc, ver in plugins:
                m = re.search(r"#[A-Za-z0-9_]+", desc)
                if m:
                    # 把描述里的 # 前缀替换成用户配置的实际前缀
                    cmd  = actual_prefix + m.group(0)[1:]
                    rest = (desc[:m.start()] + desc[m.end():]).strip().strip("，,、 ")
                    lines.append(f"● {name}  `{cmd}`  {rest}")
                else:
                    lines.append(f"● {name}  {desc}")

            msg = await self.client.send_message(
                event.chat_id,
                "\n".join(lines),
                parse_mode="md",
            )
            await asyncio.sleep(15)
            try:
                await msg.delete()
            except Exception:
                pass

    def _scan_plugins(self) -> list[tuple[str, str, str]]:
        """返回本账号已加载的插件 [(name, description, version), ...]（直接读插件实例，不重新导入）"""
        pm = get_manager(self.client)
        if pm is None:
            return [(self.name, self.description or "—", self.version)]
        return [
            (p.name, p.description or "—", p.version)
            for p in pm.plugins.values()
        ]
