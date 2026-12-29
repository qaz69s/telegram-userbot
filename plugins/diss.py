"""
插件: diss —— 用 AI 阴损骂人（无粗口，有文化）

用法:
  #diss                        —— 随机骂一句
  回复消息 + #diss              —— 针对被回复内容骂
  回复消息 + #diss <追加要求>   —— 带方向骂
  对方回复我们的 diss 消息时     —— 自动继续反骂

依赖:
  共用 #ai 插件的 Gemini API Key（#ai key <key> 设置即可）
"""
import logging
import random
import re
import time
from collections import OrderedDict, deque

from telethon import events

from core.gemini import (
    NO_KEY_TIP, GeminiError, aiohttp_available, get_api_key, get_model,
    get_timeout, query, safe_delete, send_long, show_error, temp_tip,
)
from core.plugin_base import BasePlugin

logger = logging.getLogger(__name__)

_DEFAULT_TIMEOUT = 60

# 自动反骂限流
_TRACK_MAX        = 300      # 最多记录的 diss 消息数
_COUNTER_COOLDOWN = 45       # 同一会话两次自动反骂的最小间隔（秒）
_COUNTER_WINDOW   = 600      # 统计窗口（秒）
_COUNTER_MAX      = 5        # 窗口内同一会话最多自动反骂次数

_STYLE_PROMPTS = [
    # 降维打击型：像看小动物表演，用怜悯感碾压对方智力
    (
        "你是一个傲然俯视的智者，骂人时带着一种'看小动物表演'的怜悯感。规则如下：\n"
        "1. 禁止粗口脏字，语气平静甚至带点叹息\n"
        "2. 让对方感觉自己是在跳梁表演，而你只是个无聊旁观者\n"
        "3. 短平快，1～3 句，像在解说智力低下者的行为\n"
        "4. 针对对方内容，精准戳破其逻辑漏洞或认知局限\n"
        "5. 读完让对方觉得自己是个可怜的笑话，你连生气都懒得生\n"
        "【严格要求】只输出一段骂人的话，不要给多个版本、不要分点、不要任何前缀说明。"
    ),
    # 阴阳怪气型：满满的被动攻击，字字藏刀
    (
        "你是贴吧阴阳怪气大师，每句话都让人感觉被绕进去了。规则如下：\n"
        "1. 禁止粗口脏字，但要字字都是内伤\n"
        "2. 用'也是''确实''挺好的'等词包裹刀子，让对方读完才回过神\n"
        "3. 短平快，1～3 句，表面关心实则嘲讽\n"
        "4. 针对对方内容，找到最窘迫的点阴阳一把\n"
        "5. 读完让对方哑口无言，还说不出你哪里不对\n"
        "【严格要求】只输出一段骂人的话，不要给多个版本、不要分点、不要任何前缀说明。"
    ),
    # 降智反弹型：反将一军，把对方的攻击变成笑话
    (
        "你是贴吧降维反弹高手，专门把对方的攻击反手扔回去。规则如下：\n"
        "1. 禁止粗口脏字，但要让对方的攻击变成笑柄\n"
        "2. 用逻辑或反问揭示对方言论有多荒谬，顺带展示其认知水平\n"
        "3. 短平快，1～3 句，反将一军，让对方搬起石头砸自己脚\n"
        "4. 针对对方内容，找出最自打嘴巴的漏洞\n"
        "5. 读完让对方意识到自己才是那个蠢的\n"
        "【严格要求】只输出一段骂人的话，不要给多个版本、不要分点、不要任何前缀说明。"
    ),
]


class DissPlugin(BasePlugin):
    name        = "diss"
    description = "#diss 用 AI 阴损骂人，对方回复后自动反骂"
    version     = "1.1.0"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._timeout: int = _DEFAULT_TIMEOUT
        # 记录我们发出的 diss 消息 (chat_id, msg_id)，用于识别对方的反击；按插入顺序淘汰最旧的
        self._diss_msgs: "OrderedDict[tuple[int, int], None]" = OrderedDict()
        # 每个会话最近的自动反骂时间戳
        self._counter_times: dict[int, deque] = {}

    async def on_startup(self):
        if not aiohttp_available():
            logger.error("[diss] 未安装 aiohttp，请手动运行 pip install aiohttp")
        self._timeout = get_timeout(_DEFAULT_TIMEOUT)
        if not await get_api_key(self.db):
            logger.warning("[diss] 未设置 API Key，请发送 #ai key <key> 配置")
        else:
            logger.info("[diss] 插件就绪，模型: %s", await get_model(self.db, "diss"))

    async def setup(self):
        prefix = re.escape(self.config.get("CMD_PREFIX", "#"))

        # ── 主命令 #diss ───────────────────────────────────

        @self.client.on(events.NewMessage(
            outgoing=True,
            pattern=rf"(?i)^{prefix}diss(?:\s+([\s\S]+))?$",
        ))
        async def cmd_handler(event):
            await safe_delete(event)

            # 每次从 kv 读取，#ai key 修改后立即生效
            if not await get_api_key(self.db):
                await temp_tip(self.client, event.chat_id, NO_KEY_TIP, 5)
                return

            extra        = (event.pattern_match.group(1) or "").strip()
            replied_text = ""
            replied_msg  = None

            if event.is_reply:
                try:
                    replied_msg  = await event.get_reply_message()
                    replied_text = (replied_msg.raw_text or "").strip()
                except Exception:
                    pass

            if replied_text and extra:
                prompt = f"对方说：「{replied_text}」\n\n额外骂人方向：{extra}"
            elif replied_text:
                prompt = f"对方说：「{replied_text}」\n请针对这句话阴损地骂他。"
            elif extra:
                prompt = f"请按照以下方向骂人：{extra}"
            else:
                prompt = "请随机用一段阴损有文化的话骂人。"

            tip = await self.client.send_message(event.chat_id, "酝酿中...")
            try:
                answer = await self._query(prompt)
            except GeminiError as e:
                # 错误只在临时提示里短暂显示，不以用户身份公开发出
                await show_error(tip, f"diss 失败：{e}")
                return
            await safe_delete(tip)

            sent = await send_long(
                self.client, event.chat_id, answer,
                reply_to=replied_msg.id if replied_msg else None,
            )
            for m in sent:
                self._track(event.chat_id, m.id)

        # ── 自动反骂：对方回复我们的 diss 消息时 ─────────────────────

        @self.client.on(events.NewMessage(incoming=True))
        async def counter_diss_handler(event):
            if not event.is_reply:
                return
            reply_to_id = (
                event.message.reply_to.reply_to_msg_id
                if event.message.reply_to else None
            )
            chat_id = event.chat_id
            if (chat_id, reply_to_id) not in self._diss_msgs:
                return

            text = (event.raw_text or "").strip()
            if not text:
                return

            # 不和机器人对骂，避免无限循环
            try:
                sender = await event.get_sender()
            except Exception:
                sender = None
            if sender is None or getattr(sender, "bot", False):
                return

            if not self._counter_allowed(chat_id):
                return

            if not await get_api_key(self.db):
                return

            prompt = f"对方不服，回击道：「{text}」\n请继续阴损反骂他，更犀利一些。"
            try:
                answer = await self._query(prompt)
            except GeminiError as e:
                # 自动反骂失败时静默，只记日志，绝不把错误当回复发出去
                logger.info("[diss] 自动反骂失败（chat=%s）: %s", chat_id, e)
                return

            sent = await send_long(self.client, chat_id, answer, reply_to=event.id)
            for m in sent:
                self._track(chat_id, m.id)

    # ── 工具方法 ──────────────────────────────────────────────────────

    def _track(self, chat_id: int, msg_id: int):
        """记录 diss 消息 (chat_id, msg_id)，最多保留 _TRACK_MAX 条，淘汰最旧的。"""
        key = (chat_id, msg_id)
        self._diss_msgs[key] = None
        self._diss_msgs.move_to_end(key)
        while len(self._diss_msgs) > _TRACK_MAX:
            self._diss_msgs.popitem(last=False)

    def _counter_allowed(self, chat_id: int) -> bool:
        """每会话冷却 _COUNTER_COOLDOWN 秒，且 _COUNTER_WINDOW 内最多 _COUNTER_MAX 次。
        允许时立即记一次，防止并发消息绕过限制。"""
        now = time.monotonic()
        times = self._counter_times.setdefault(chat_id, deque())
        while times and now - times[0] > _COUNTER_WINDOW:
            times.popleft()
        if times and now - times[-1] < _COUNTER_COOLDOWN:
            return False
        if len(times) >= _COUNTER_MAX:
            return False
        times.append(now)
        return True

    async def _query(self, user_content: str) -> str:
        """成功返回骂人文本；失败抛出 GeminiError（不会返回错误文本）。"""
        return await query(
            self.db, random.choice(_STYLE_PROMPTS), user_content,
            tag="diss", timeout=self._timeout,
        )
