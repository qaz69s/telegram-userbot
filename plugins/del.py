"""
插件: del —— 每天北京时间 02:00 静默删除指定群/频道中自己最早的 50 条发言

用法:
  #del on    —— 为当前群/频道启用定时删除
  #del off   —— 关闭当前群/频道的定时删除
  #del now   —— 立即对所有已启用会话执行一次删除
  #del       —— 查看已启用的会话列表（发到「已保存消息」）

说明:
  - 默认不删除任何会话，需手动 #del on 开启
  - 删除顺序：从最早到最新，老消息先清
  - 收集消息 id 后按 100 条一批删除，批次间加随机短延迟；遇 FloodWait 自动等待重试
  - 数据库键按账号 id 隔离（多账号共享同一 db）
  - 所有状态反馈均发送到「已保存消息」，不在目标频道留痕
"""
import asyncio
import html
import logging
import random
import re
from datetime import datetime, timezone, timedelta

from telethon import events, errors
from telethon.tl.types import Channel

from core.plugin_base import BasePlugin

logger = logging.getLogger(__name__)

_TZ_BEIJING  = timezone(timedelta(hours=8))
_DEL_HOUR    = 2          # 北京时间凌晨 2 点执行
_BATCH_SIZE  = 50         # 每次删除条数
_DELAY_MIN   = 0.4        # 每批删除间隔下限（秒）
_DELAY_MAX   = 1.2        # 每批删除间隔上限（秒）
_API_CHUNK   = 100        # delete_messages 单次上限
_FLOOD_MAX_WAIT = 300     # 单次 FloodWait 最长等待（秒），超过则放弃本轮
_FLOOD_RETRIES  = 3       # 每批 FloodWait 最多重试次数
_NOTIFY_TTL  = 10         # 通知消息自动删除秒数


class DelPlugin(BasePlugin):
    name        = "del"
    description = "#del 每天北京时间 02:00 自动删除群/频道中自己的 50 条历史发言"
    version     = "1.0.0"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._targets: set[int] = set()
        self._me_id: int = 0
        self._loop_task: asyncio.Task | None = None
        self._run_lock = asyncio.Lock()
        self._bg_tasks: set[asyncio.Task] = set()

    def _key(self, name: str) -> str:
        """按账号隔离的数据库键（main.py 多账号共享同一个 db）。"""
        return f"{self._me_id}:{name}"

    async def _kv_get_migrate(self, name: str):
        """读取按账号隔离的键；新键不存在时读取一次旧的全局键并迁移。"""
        val = await self.db.kv_get("del", self._key(name))
        if val is None:
            old = await self.db.kv_get("del", name)
            if old is not None:
                await self.db.kv_set("del", self._key(name), old)
                await self.db.kv_delete("del", name)
                logger.info("[del] 已将旧键 %s 迁移到账号 %s", name, self._me_id)
                val = old
        return val

    async def on_startup(self):
        me = await self.client.get_me()
        self._me_id = me.id

        saved = await self._kv_get_migrate("targets") or []
        self._targets = set(saved)

        self._loop_task = asyncio.create_task(self._auto_loop())
        logger.info("[del] 插件就绪，已启用 %d 个会话", len(self._targets))

    async def on_shutdown(self):
        if self._loop_task and not self._loop_task.done():
            self._loop_task.cancel()
            try:
                await self._loop_task
            except (asyncio.CancelledError, Exception):
                pass
        self._loop_task = None
        for t in list(self._bg_tasks):
            t.cancel()

    async def setup(self):
        prefix = re.escape(self.config.get("CMD_PREFIX", "#"))

        @self.client.on(events.NewMessage(
            outgoing=True,
            pattern=rf"(?i)^{prefix}del(?:\s+(on|off|now))?$",
        ))
        async def cmd_handler(event):
            await event.delete()
            sub     = (event.pattern_match.group(1) or "").lower()
            chat_id = event.chat_id

            if sub in ("on", "off") and not self._me_id:
                await self._notify("插件尚未就绪，请稍后再试")
                return

            if sub == "on":
                self._targets.add(chat_id)
                await self.db.kv_set("del", self._key("targets"), list(self._targets))
                await self._notify(f"已为该会话启用定时删除（每天北京时间 02:00 自动删最早 {_BATCH_SIZE} 条）")

            elif sub == "off":
                self._targets.discard(chat_id)
                await self.db.kv_set("del", self._key("targets"), list(self._targets))
                await self.db.kv_delete("del", self._key(f"cursor_{chat_id}"))
                await self.db.kv_delete("del", f"cursor_{chat_id}")   # 旧版全局键
                await self._notify("已关闭该会话的定时删除")

            elif sub == "now":
                if not self._me_id:
                    await self._notify("插件尚未就绪，请稍后再试")
                    return
                if not self._targets:
                    await self._notify("当前没有已启用的会话。请先进入目标群/频道发送 #del on")
                    return
                if self._run_lock.locked():
                    await self._notify("删除任务正在执行中，请稍后再试")
                    return
                await self._notify(f"开始对 {len(self._targets)} 个会话执行删除...")
                total = await self._run_all()
                await self._notify(f"完成，共删除 {total} 条", ttl=60)

            else:
                if not self._targets:
                    await self._notify("当前未启用任何会话。进入目标群/频道发送 #del on 开启。")
                else:
                    lines = ["<b>#del 已启用列表</b>\n"]
                    for cid in self._targets:
                        try:
                            entity = await self.client.get_entity(cid)
                            title  = getattr(entity, "title", None) or getattr(entity, "username", str(cid))
                        except Exception:
                            title = str(cid)
                        lines.append(f"- {html.escape(title)}  <code>{cid}</code>")
                    await self._notify("\n".join(lines))

    # ── 定时循环 ─────────────────────────────────────────────────────

    async def _auto_loop(self):
        """每天北京时间 _DEL_HOUR:00 执行删除。"""
        while True:
            now = datetime.now(_TZ_BEIJING)
            # 计算到下一个 _DEL_HOUR:00 的秒数
            target = now.replace(hour=_DEL_HOUR, minute=0, second=0, microsecond=0)
            if now.hour >= _DEL_HOUR:
                target += timedelta(days=1)
            wait = (target - now).total_seconds()
            logger.info("[del] 下次删除在 %.1f 小时后（北京时间 %02d:00）", wait / 3600, _DEL_HOUR)
            await asyncio.sleep(wait)

            if not self._me_id:
                continue
            try:
                total = await self._run_all()
                logger.info("[del] 自动删除完成，共 %d 条", total)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.exception("[del] 自动删除异常: %s", e)
            # 防止同一秒内重复触发
            await asyncio.sleep(1)

    async def _run_all(self) -> int:
        """遍历已启用会话，执行删除，返回总删除数（加锁防止 #del now 与定时任务重叠）。"""
        async with self._run_lock:
            return await self._run_all_locked()

    async def _run_all_locked(self) -> int:
        total = 0
        for chat_id in list(self._targets):
            try:
                count = await self._delete_in_chat(chat_id)
                try:
                    entity = await self.client.get_entity(chat_id)
                    title = getattr(entity, "title", None) or getattr(entity, "username", str(chat_id))
                except Exception:
                    title = str(chat_id)
                logger.info("[del] chat=%s 删除 %d 条", chat_id, count)
                await self._notify(f"{html.escape(title)}：删除 {count} 条", ttl=120)
                total += count
            except Exception as e:
                logger.warning("[del] 删除失败 chat=%s: %s", chat_id, e)
        return total

    # ── 核心删除逻辑 ─────────────────────────────────────────────────

    async def _delete_in_chat(self, chat_id: int) -> int:
        """
        从历史最早处开始，每次删除最多 _BATCH_SIZE 条自己的消息。

        - 群组 / 超级群组：from_user="me" 服务端过滤
        - 广播频道：帖子的 sender_id 为频道 id，改为客户端按 msg.out 过滤
        使用 min_id 游标记录进度；先收集 id，再按 100 条一批 delete_messages。
        """
        cursor_key = f"cursor_{chat_id}"
        min_id: int = await self._kv_get_migrate(cursor_key) or 0

        try:
            entity = await self.client.get_entity(chat_id)
        except Exception as e:
            logger.warning("[del] 获取会话失败 chat=%s: %s", chat_id, e)
            return 0
        is_broadcast = isinstance(entity, Channel) and bool(getattr(entity, "broadcast", False))

        ids: list[int] = []
        last_scanned = min_id
        try:
            if is_broadcast:
                async for msg in self.client.iter_messages(
                    entity, reverse=True, min_id=min_id,
                ):
                    last_scanned = msg.id
                    if msg.out:
                        ids.append(msg.id)
                        if len(ids) >= _BATCH_SIZE:
                            break
            else:
                async for msg in self.client.iter_messages(
                    entity, reverse=True, min_id=min_id,
                    from_user="me", limit=_BATCH_SIZE,
                ):
                    last_scanned = msg.id
                    ids.append(msg.id)
        except Exception as e:
            logger.warning("[del] 扫描失败 chat=%s: %s", chat_id, e)

        deleted, progress_id, aborted = await self._delete_ids(entity, ids)

        # 推进游标：全部处理完则推进到扫描末尾；中途因 FloodWait 放弃则只推进到已处理位置
        new_cursor = progress_id if aborted else max(last_scanned, progress_id)
        if new_cursor > min_id:
            await self.db.kv_set("del", self._key(cursor_key), new_cursor)

        return deleted

    async def _delete_ids(self, entity, ids: list[int]) -> tuple[int, int, bool]:
        """按批删除，返回 (删除数, 已处理到的最大 id, 是否因 FloodWait 中止)。"""
        deleted = 0
        progress_id = 0
        for i in range(0, len(ids), _API_CHUNK):
            batch = ids[i:i + _API_CHUNK]
            attempt = 0
            while True:
                try:
                    await self.client.delete_messages(entity, batch)
                    deleted += len(batch)
                    break
                except errors.FloodWaitError as e:
                    attempt += 1
                    wait = e.seconds + 1
                    if attempt > _FLOOD_RETRIES or wait > _FLOOD_MAX_WAIT:
                        logger.warning("[del] FloodWait %ss 超出上限，本轮中止（已删 %d 条）",
                                       e.seconds, deleted)
                        return deleted, progress_id, True
                    logger.warning("[del] FloodWait，等待 %ss 后重试（第 %d 次）", wait, attempt)
                    await asyncio.sleep(wait)
                except Exception as e:
                    logger.warning("[del] 批量删除失败 %s..%s: %s", batch[0], batch[-1], e)
                    break
            progress_id = max(progress_id, max(batch))
            await asyncio.sleep(random.uniform(_DELAY_MIN, _DELAY_MAX))
        return deleted, progress_id, False

    # ── 发到「已保存消息」，不在目标频道留痕 ─────────────────────────

    async def _notify(self, text: str, ttl: int = _NOTIFY_TTL):
        try:
            msg = await self.client.send_message("me", text, parse_mode="html")
            if ttl > 0:
                async def _delete_later():
                    await asyncio.sleep(ttl)
                    try:
                        await msg.delete()
                    except Exception:
                        pass
                t = asyncio.create_task(_delete_later())
                self._bg_tasks.add(t)
                t.add_done_callback(self._bg_tasks.discard)
        except Exception as e:
            logger.warning("[del] 通知发送失败: %s", e)
