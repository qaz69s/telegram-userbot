"""
插件管理器（Telethon 版）
自动扫描 plugins/ 目录，加载所有 BasePlugin 子类
"""
import asyncio
import html
import importlib.util
import inspect
import logging
import sys
import weakref
from pathlib import Path

from telethon import TelegramClient, events

from core.plugin_base import BasePlugin

logger = logging.getLogger(__name__)

STARTUP_TIMEOUT = 20   # 等待 on_startup 的最长秒数，超时的继续在后台跑，不阻塞命令注册

# client → PluginManager，供 #help 等插件读取本账号已加载的插件实例（多账号各自独立）
_MANAGERS: "weakref.WeakKeyDictionary[TelegramClient, PluginManager]" = weakref.WeakKeyDictionary()


def get_manager(client: TelegramClient) -> "PluginManager | None":
    """返回该 client 对应的插件管理器（未创建时返回 None）"""
    return _MANAGERS.get(client)


class PluginManager:
    def __init__(self, client: TelegramClient, db, config: dict, plugin_dir: str = "plugins"):
        self.client     = client
        self.db         = db
        self.config     = config
        self.plugin_dir = Path(plugin_dir)
        self._plugins: dict[str, BasePlugin] = {}
        self._tasks: set[asyncio.Task] = set()      # 持有后台任务引用，防止被 GC 回收
        _MANAGERS[client] = self

    def _spawn(self, coro, name: str | None = None) -> asyncio.Task:
        t = asyncio.create_task(coro, name=name)
        self._tasks.add(t)
        t.add_done_callback(self._tasks.discard)
        return t

    def load_all(self) -> list[str]:
        loaded = []
        for py_file in sorted(self.plugin_dir.glob("*.py")):
            if py_file.stem.startswith("_"):
                continue
            try:
                module_name = f"plugins.{py_file.stem}"
                spec = importlib.util.spec_from_file_location(module_name, py_file)
                mod  = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
                sys.modules[module_name] = mod
                for _, obj in inspect.getmembers(mod, inspect.isclass):
                    if (issubclass(obj, BasePlugin)
                            and obj is not BasePlugin
                            and obj.__module__ == module_name):
                        inst = obj(self.client, self.db, self.config)
                        if not inst.name:
                            continue
                        self._plugins[inst.name] = inst
                        loaded.append(inst.name)
                        logger.info("[plugin_manager] 已加载: %s", inst)
            except Exception as e:
                logger.exception("[plugin_manager] 加载 %s 失败: %s", py_file, e)
        return loaded

    def _register_help_handler(self):
        prefix = self.config.get("CMD_PREFIX", "#")

        @self.client.on(events.NewMessage(outgoing=True))
        async def _help_handler(event):
            try:
                text = event.raw_text.strip()
                if not text.startswith(prefix):
                    return
                rest = text[len(prefix):]
                parts = rest.split(None, 1)
                if len(parts) != 2:
                    return
                name, subcmd = parts[0].lower(), parts[1].lower()
                if subcmd != "help":
                    return
                plugin = self._plugins.get(name)
                if not plugin:
                    return
                mod_name = "plugins." + name
                mod = sys.modules.get(mod_name)
                doc = (mod.__doc__ or "").strip() if mod else ""
                lines = ["<b>#" + html.escape(name) + "</b>"]
                if plugin.description:
                    lines.append(html.escape(plugin.description))
                if doc:
                    lines.append("")
                    lines.append(html.escape(doc))
                text_out = "\n".join(lines)
                await event.delete()
                msg = await self.client.send_message(event.chat_id, text_out, parse_mode='html')
                async def _cleanup():
                    await asyncio.sleep(30)
                    try:
                        await msg.delete()
                    except Exception:
                        pass
                self._spawn(_cleanup())
                logger.info("[plugin_manager] help handler: #%s help", name)
                raise events.StopPropagation
            except events.StopPropagation:
                raise
            except Exception as e:
                logger.warning("[plugin_manager] help handler error: %s", e)

    async def setup_all(self):
        self._register_help_handler()

        async def _safe_setup(p):
            try:
                await p.setup()
            except Exception as e:
                logger.exception("[plugin_manager] 插件 %s setup() 失败: %s", p.name, e)

        await asyncio.gather(*[_safe_setup(p) for p in self._plugins.values()])

    async def startup_all(self):
        async def _safe_startup(p):
            try:
                await p.on_startup()
            except Exception as e:
                logger.exception("[plugin_manager] 插件 %s on_startup() 失败: %s", p.name, e)

        tasks = {
            self._spawn(_safe_startup(p), name=f"startup:{p.name}"): p
            for p in self._plugins.values()
        }
        if not tasks:
            return
        # 不取消慢的 on_startup（可能在装依赖 / 登录），只是不再等待它，继续注册命令
        _, pending = await asyncio.wait(tasks, timeout=STARTUP_TIMEOUT)
        for t in pending:
            logger.warning(
                "[plugin_manager] 插件 %s on_startup() 超过 %ds 未完成，转入后台继续执行",
                tasks[t].name, STARTUP_TIMEOUT,
            )

    async def shutdown_all(self):
        for t in list(self._tasks):
            t.cancel()
        for p in self._plugins.values():
            try:
                await p.on_shutdown()
            except Exception as e:
                logger.exception("[plugin_manager] 插件 %s on_shutdown() 失败: %s", p.name, e)

    @property
    def plugins(self) -> dict[str, BasePlugin]:
        return dict(self._plugins)

