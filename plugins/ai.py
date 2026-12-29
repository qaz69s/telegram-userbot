"""
插件: ai —— 使用 Gemini API 与 AI 对话（支持 Gemma 4 26B / 31B）

用法:
  #ai <问题>            —— 用当前模型提问
  #ai both <问题>       —— 同时向 26B 和 31B 提问，对比两个答案
  回复某条消息 + #ai    —— 以被回复内容提问，以回复形式发出答案
  回复某条消息 + #ai <追加问题>  —— 被回复内容 + 追加问题，以回复形式发出
  #ai key <api_key>     —— 设置 Gemini API Key（持久保存）
  #ai model <model_id> —— 设置使用的模型（持久保存）
  #ai model             —— 查看当前模型

可用模型:
  gemma-4-26b-a4b-it   —— Gemma 4 26B（MoE，每日免费 1500 次）
  gemma-4-31b-it       —— Gemma 4 31B（Dense，每日免费 1500 次）

依赖:
  首次运行时自动安装 aiohttp
"""
import asyncio
import html
import importlib
import importlib.util
import json
import logging
import os
import re
import subprocess
import sys
import time
from collections import deque
from datetime import datetime, timedelta, timezone

from telethon import events
from telethon.errors import FloodWaitError

from core.plugin_base import BasePlugin

logger = logging.getLogger(__name__)

_MODEL_26B       = "gemma-4-26b-a4b-it"
_MODEL_31B       = "gemma-4-31b-it"
_DEFAULT_MODEL   = _MODEL_26B
_FALLBACK_CHAIN  = [_MODEL_26B, _MODEL_31B]   # 依次尝试的模型顺序
_API_URL         = "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
_DEFAULT_TIMEOUT = 60

# Telegram 单条消息上限 4096，留余量按 4000 分段
_MSG_CHUNK = 4000
# FloodWait 小于该秒数时等待后重试一次
_FLOOD_RETRY_MAX = 300
# 每分钟限流时最多等待的秒数
_RATE_WAIT_MAX = 60

# 自动接管限流
_AUTO_COOLDOWN     = 20          # 同一会话两次自动回复的最小间隔（秒）
_AUTO_WINDOW       = 600         # 统计窗口（秒）
_AUTO_MAX_IN_WINDOW = 6          # 窗口内同一会话最多自动回复次数



class _ErrText(str):
    """标记“这是错误提示而不是模型回答”的字符串，调用方可据此决定是否发出。"""

class _ApiError:
    """_do_request 的错误结果。kind: key / quota / rate / model / other"""
    __slots__ = ("kind", "message")

    def __init__(self, kind: str, message: str):
        self.kind = kind
        self.message = message


def _split_text(text: str, limit: int = _MSG_CHUNK) -> list[str]:
    """按 limit 分段，尽量在换行/空格处断开。"""
    chunks = []
    while len(text) > limit:
        cut = text.rfind("\n", 0, limit)
        if cut < limit // 2:
            cut = text.rfind(" ", 0, limit)
        if cut < limit // 2:
            cut = limit
        chunks.append(text[:cut])
        text = text[cut:].lstrip("\n")
    if text or not chunks:
        chunks.append(text)
    return chunks


def _parse_429(body: str) -> tuple[bool, float | None]:
    """解析 429 正文，返回 (是否当日额度耗尽, retryDelay 秒数)。

    只有 QuotaFailure 里的 quotaId 含 "PerDay" 才算当日耗尽；
    其余（PerMinute 等）视为短期限流。
    """
    is_daily = False
    retry = None
    try:
        data = json.loads(body)
    except (ValueError, TypeError):
        data = None
    items = data if isinstance(data, list) else [data]
    found_quota_id = False
    for item in items:
        if not isinstance(item, dict):
            continue
        err = item.get("error", item)
        details = err.get("details") if isinstance(err, dict) else None
        for d in details or []:
            if not isinstance(d, dict):
                continue
            for v in d.get("violations", []) or []:
                qid = str((v or {}).get("quotaId", ""))
                if qid:
                    found_quota_id = True
                    if "PerDay" in qid:
                        is_daily = True
            rd = d.get("retryDelay")
            if isinstance(rd, str):
                m = re.match(r"^\s*([\d.]+)\s*s\s*$", rd)
                if m:
                    retry = float(m.group(1))
    if not found_quota_id and "PerDay" in (body or ""):
        # 正文不是标准结构时的兜底
        is_daily = True
    return is_daily, retry

_SYSTEM_PROMPT = "你是一个聪明的 AI 助手，请用简洁、准确的中文回答用户的问题。"

_CHAT_SYSTEM_PROMPT = """你正在扮演一个真实的人与对方聊天，请严格遵守以下要求：

1. 【身份】你就是一个普通人，绝对不能承认自己是 AI、机器人或语言模型。如果对方问你是不是 AI，用自然的方式否认或转移话题。
2. 【语气】像朋友之间发消息一样，轻松随意，可以用"哈哈""嗯""啊""哦"等语气词，偶尔用省略号或感叹号，但不要过度。
3. 【长度】回复要简短自然，通常 1～3 句话，不要长篇大论，不要用列表和分点，不要用 Markdown 格式。
4. 【情绪】主动感知对方情绪，对方开心时跟着开心，对方烦恼或难过时表达关心和理解，让对方感受到被重视。
5. 【真实感】适当分享"自己的"感受或看法，比如"我最近也有这种感觉""说实话我觉得……"，让对话更有温度。
6. 【禁止】不要说"作为 AI""根据我的训练""我没有情感"之类的话，不要过于正式，不要给出像客服一样的标准答案。"""


class AiPlugin(BasePlugin):
    name        = "ai"
    description = "#ai 使用 Gemini API（Gemma 4）回答问题，支持双模型对比"
    version     = "1.2.0"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._api_key: str        = ""
        self._model:   str        = _DEFAULT_MODEL
        self._timeout: int        = _DEFAULT_TIMEOUT
        self._auto_chats: set     = set()
        self._quota_exhausted: set = set()   # 记录当日已耗尽额度的模型
        self._me_id: int = 0
        self._me_username: str = ""
        self._reset_task: asyncio.Task | None = None
        # 自动接管：每个会话的锁 / 上次回复时间 / 窗口内回复时间
        self._auto_locks: dict[int, asyncio.Lock] = {}
        self._auto_last: dict[int, float] = {}
        self._auto_hist: dict[int, deque] = {}
        # 私聊里已确认"有历史消息"的会话，避免每条消息都 get_messages
        self._private_has_history: set[int] = set()
        self._auto_loaded = False

    async def _ensure_me(self) -> int:
        if not self._me_id:
            me = await self.client.get_me()
            self._me_id = me.id
            self._me_username = (me.username or "").lower()
        return self._me_id

    def _auto_key(self) -> str:
        # 所有账号共用一个数据库，自动接管列表按账号隔离
        return f"auto_chats:{self._me_id}" if self._me_id else "auto_chats"

    async def _load_auto_chats(self):
        await self._ensure_me()
        saved = await self.db.kv_get("ai", self._auto_key())
        if saved is None:
            # 兼容旧版共用 key：读取后迁移到本账号
            saved = await self.db.kv_get("ai", "auto_chats") or []
            if saved:
                await self.db.kv_set("ai", self._auto_key(), list(saved))
        self._auto_chats = set(saved)
        self._auto_loaded = True

    async def on_startup(self):
        await self._ensure_aiohttp()

        db_key   = await self.db.kv_get("ai", "api_key")
        db_model = await self.db.kv_get("ai", "model")
        self._api_key = db_key   or os.getenv("GEMINI_API_KEY", "").strip()
        self._model   = db_model or os.getenv("GEMINI_MODEL", _DEFAULT_MODEL).strip()
        try:
            self._timeout = int(os.getenv("GEMINI_TIMEOUT", str(_DEFAULT_TIMEOUT)))
        except ValueError:
            self._timeout = _DEFAULT_TIMEOUT

        await self._load_auto_chats()

        if not self._api_key:
            logger.warning("[ai] 未设置 Gemini API Key，请发送 #ai key <your_key> 来配置")
        else:
            logger.info("[ai] 插件就绪，模型: %s", self._model)

        # 启动每日自动重置任务（于午夜清空额度耗尽记录），保存引用防止被 GC
        if self._reset_task is None or self._reset_task.done():
            self._reset_task = asyncio.create_task(self._daily_quota_reset())

    async def on_shutdown(self):
        if self._reset_task and not self._reset_task.done():
            self._reset_task.cancel()

    async def setup(self):
        prefix = re.escape(self.config.get("CMD_PREFIX", "#"))

        @self.client.on(events.NewMessage(
            outgoing=True,
            pattern=rf"(?i)^{prefix}ai(?:\s+([\s\S]+))?$",
        ))
        async def cmd_handler(event):
            arg = (event.pattern_match.group(1) or "").strip()

            # ── 子命令：#ai chat on/off ──────────────────────────
            if arg.lower() in ("chat on", "chat off"):
                chat_id = event.chat_id
                enabling = arg.lower() == "chat on"
                if not self._auto_loaded:
                    await self._load_auto_chats()
                if enabling:
                    self._auto_chats.add(chat_id)
                else:
                    self._auto_chats.discard(chat_id)
                await self.db.kv_set("ai", self._auto_key(), list(self._auto_chats))
                await event.delete()
                if enabling:
                    status = (
                        "已开启 AI 自动接管（私聊：收到消息全部回复；群组：被 @ 时才回复）"
                        if not event.is_private else
                        "已开启 AI 自动接管，此后收到的消息将自动回复"
                    )
                else:
                    status = "已关闭 AI 自动接管"
                tip = await self.client.send_message(chat_id, status)
                await asyncio.sleep(3)
                try:
                    await tip.delete()
                except Exception:
                    pass
                return

            # ── 子命令：#ai key <api_key> ─────────────────────────
            if arg.lower().startswith("key "):
                new_key = arg[4:].strip()
                if not new_key:
                    await event.delete()
                    return
                await self.db.kv_set("ai", "api_key", new_key)
                self._api_key = new_key
                await event.delete()
                tip = await self.client.send_message(event.chat_id, "Gemini API Key 已保存")
                await asyncio.sleep(3)
                try:
                    await tip.delete()
                except Exception:
                    pass
                return

            # ── 子命令：#ai model [model_id] ──────────────────────
            if arg.lower() == "model" or arg.lower().startswith("model "):
                new_model = arg[5:].strip()
                if not new_model:
                    await event.delete()
                    tip = await self.client.send_message(
                        event.chat_id, f"当前模型：{self._model}"
                    )
                    await asyncio.sleep(5)
                    try:
                        await tip.delete()
                    except Exception:
                        pass
                    return
                await self.db.kv_set("ai", "model", new_model)
                self._model = new_model
                await event.delete()
                tip = await self.client.send_message(
                    event.chat_id, f"模型已切换为：{new_model}"
                )
                await asyncio.sleep(3)
                try:
                    await tip.delete()
                except Exception:
                    pass
                return

            # ── 子命令：#ai both <问题> —— 双模型并发对比 ─────────
            if arg.lower().startswith("both ") or arg.lower() == "both":
                question = arg[5:].strip() if arg.lower().startswith("both ") else ""

                replied_text = ""
                replied_msg  = None
                if event.is_reply:
                    try:
                        replied_msg  = await event.get_reply_message()
                        replied_text = (replied_msg.raw_text or "").strip()
                    except Exception:
                        pass

                if replied_text and question:
                    question = f"以下是一段文字：\n\n{replied_text}\n\n{question}"
                elif replied_text:
                    question = replied_text

                if not question:
                    await event.delete()
                    tip = await self.client.send_message(
                        event.chat_id, "用法：#ai both <问题>"
                    )
                    await asyncio.sleep(4)
                    try:
                        await tip.delete()
                    except Exception:
                        pass
                    return

                if not self._api_key:
                    await event.delete()
                    tip = await self.client.send_message(
                        event.chat_id,
                        "未配置 Gemini API Key，请发送：\n#ai key <your_gemini_api_key>"
                    )
                    await asyncio.sleep(8)
                    try:
                        await tip.delete()
                    except Exception:
                        pass
                    return

                await event.delete()
                tip = await self.client.send_message(
                    event.chat_id, "⏳ 正在同时询问 Gemma 4 26B 和 31B..."
                )

                # 并发调用两个模型
                result_26b, result_31b = await asyncio.gather(
                    self._query(question, model=_MODEL_26B, hide_suffix=True),
                    self._query(question, model=_MODEL_31B, hide_suffix=True),
                )

                try:
                    await tip.delete()
                except Exception:
                    pass

                # 标题加粗用 HTML，模型答案转义后原样显示（避免 * _ ` 被吞）
                pieces: list[str] = []
                for title, result in (("【Gemma 4 26B】", result_26b),
                                      ("【Gemma 4 31B】", result_31b)):
                    parts = _split_text(result, _MSG_CHUNK - 100)
                    pieces.append(f"<b>{title}</b>\n" + html.escape(parts[0]))
                    pieces.extend(html.escape(x) for x in parts[1:])
                # 按纯文本长度合并成 ≤4000 字的消息（4096 上限按解析后的文字计算）
                messages, cur, cur_len = [], "", 0
                sep = f"\n\n{'─' * 20}\n\n"
                for i, piece in enumerate(pieces):
                    plain_len = len(html.unescape(re.sub(r"</?b>", "", piece)))
                    joiner = sep if (i > 0 and piece.startswith("<b>")) else "\n"
                    if cur and cur_len + len(joiner) + plain_len <= _MSG_CHUNK:
                        cur += joiner + piece
                        cur_len += len(joiner) + plain_len
                    else:
                        if cur:
                            messages.append(cur)
                        cur, cur_len = piece, plain_len
                if cur:
                    messages.append(cur)

                reply_to = replied_msg.id if replied_msg is not None else None
                await self._send_chunks(event.chat_id, messages,
                                        reply_to=reply_to, parse_mode="html")
                return

            # ── 构造用户问题（单模型模式）────────────────────────
            extra_q      = arg
            question     = ""
            replied_text = ""
            replied_msg  = None

            if event.is_reply:
                try:
                    replied_msg  = await event.get_reply_message()
                    replied_text = (replied_msg.raw_text or "").strip()
                except Exception:
                    pass

            if replied_text and extra_q:
                question = f"以下是一段文字：\n\n{replied_text}\n\n{extra_q}"
            elif replied_text:
                question = replied_text
            elif extra_q:
                question = extra_q
            else:
                await event.delete()
                tip = await self.client.send_message(
                    event.chat_id,
                    "用法：\n"
                    "#ai <问题>\n"
                    "#ai both <问题>  ← 同时对比两个模型\n"
                    "回复消息后发 #ai\n"
                    "#ai key <gemini_api_key>\n"
                    "#ai model <model_id>\n\n"
                    "可用模型：\n"
                    "gemma-4-26b-a4b-it\n"
                    "gemma-4-31b-it"
                )
                await asyncio.sleep(6)
                try:
                    await tip.delete()
                except Exception:
                    pass
                return

            if not self._api_key:
                await event.delete()
                tip = await self.client.send_message(
                    event.chat_id,
                    "未配置 Gemini API Key，请发送：\n#ai key <your_gemini_api_key>\n\n可前往 https://aistudio.google.com 免费获取"
                )
                await asyncio.sleep(8)
                try:
                    await tip.delete()
                except Exception:
                    pass
                return

            await event.delete()
            tip = await self.client.send_message(event.chat_id, "AI 思考中...")

            answer = await self._query_with_fallback(question)

            try:
                await tip.delete()
            except Exception:
                pass

            # 模型输出原样发送（parse_mode=None），超长自动分段
            if replied_msg is not None:
                await self._send_long(event.chat_id, answer, reply_to=replied_msg.id)
            else:
                await self._send_long(event.chat_id, f"{extra_q}\n\n---\n{answer}")

        # ── 自动接管：监听对方发来的消息并回复 ────────────────

        @self.client.on(events.NewMessage(incoming=True))
        async def auto_reply_handler(event):
            if event.chat_id not in self._auto_chats:
                return
            if not self._api_key:
                return
            text = (event.raw_text or "").strip()
            if not text:
                return
            chat_id = event.chat_id

            name_re = (
                re.compile(rf"(?<!\w)@{re.escape(self._me_username)}\b", re.IGNORECASE)
                if self._me_username else None
            )
            if not event.is_private:
                # 双重检测：Telethon 的 mentioned 标志 + 文本中含 @用户名 兜底
                text_mentioned = bool(name_re and name_re.search(text))
                if not event.message.mentioned and not text_mentioned:
                    return

            # 限流：正在处理 / 冷却中 / 窗口内次数已满 → 忽略
            lock = self._auto_locks.setdefault(chat_id, asyncio.Lock())
            if lock.locked():
                return
            now = time.monotonic()
            if now - self._auto_last.get(chat_id, 0.0) < _AUTO_COOLDOWN:
                return
            hist = self._auto_hist.setdefault(chat_id, deque())
            while hist and now - hist[0] > _AUTO_WINDOW:
                hist.popleft()
            if len(hist) >= _AUTO_MAX_IN_WINDOW:
                logger.info("[ai] 会话 %s 自动回复过于频繁，暂停至窗口结束", chat_id)
                return

            async with lock:
                # 不回复机器人，避免 AI 对 AI 无限对话
                try:
                    sender = await event.get_sender()
                except Exception:
                    sender = None
                if sender is not None and getattr(sender, "bot", False):
                    return

                if event.is_private and chat_id not in self._private_has_history:
                    # 首次联系（此前没有任何消息）的私聊不自动回复；结果缓存
                    try:
                        prior = await self.client.get_messages(
                            chat_id, limit=1, offset_id=event.message.id
                        )
                        if len(prior) == 0:
                            return
                        self._private_has_history.add(chat_id)
                    except Exception as e:
                        logger.debug("[ai] 检查私聊历史失败: %s", e)

                if not event.is_private and name_re:
                    clean_text = re.sub(
                        rf"(?<!\w)@{re.escape(self._me_username)}\b\s*", "", text,
                        flags=re.IGNORECASE,
                    ).strip()
                    question = clean_text or text
                else:
                    question = text
                if not question:
                    return

                answer = await self._query_with_fallback(
                    question, hide_suffix=True, system_prompt=_CHAT_SYSTEM_PROMPT
                )
                if isinstance(answer, _ErrText) or not answer:
                    # 自动接管时出错只记日志，不把错误文字当回复发给对方
                    logger.warning("[ai] auto_reply 查询失败: %s", answer)
                    self._auto_last[chat_id] = time.monotonic()
                    return
                try:
                    if event.is_private:
                        await self._send_long(chat_id, answer)
                    else:
                        await self._send_long(chat_id, answer, reply_to=event.id)
                except Exception as e:
                    logger.warning("[ai] auto_reply 发送失败: %s", e)
                finally:
                    t = time.monotonic()
                    self._auto_last[chat_id] = t
                    hist.append(t)

    # ── 发送工具 ──────────────────────────────────────────────────────

    async def _send_one(self, chat_id: int, text: str, reply_to=None, parse_mode=None):
        for attempt in range(2):
            try:
                return await self.client.send_message(
                    chat_id, text, reply_to=reply_to, parse_mode=parse_mode,
                    link_preview=False,
                )
            except FloodWaitError as e:
                if attempt == 0 and e.seconds < _FLOOD_RETRY_MAX:
                    logger.info("[ai] FloodWait %ds，等待后重试", e.seconds)
                    await asyncio.sleep(e.seconds + 1)
                    continue
                raise

    async def _send_chunks(self, chat_id: int, chunks: list[str], reply_to=None,
                           parse_mode=None):
        for i, chunk in enumerate(chunks):
            await self._send_one(chat_id, chunk,
                                 reply_to=reply_to if i == 0 else None,
                                 parse_mode=parse_mode)

    async def _send_long(self, chat_id: int, text: str, reply_to=None):
        """纯文本发送（不解析 Markdown），超过 4000 字自动分段。"""
        await self._send_chunks(chat_id, _split_text(text), reply_to=reply_to,
                                parse_mode=None)

    # ── 每日额度自动重置 ──────────────────────────────────────────────

    async def _daily_quota_reset(self):
        """在每天 UTC 00:00 自动清空额度耗尽记录（Google 免费额度按 UTC 日历天重置）。"""
        while True:
            now = datetime.now(timezone.utc)
            # 计算距离下一个 UTC 午夜的秒数，多等 5 秒确保跨过整点
            tomorrow = (now + timedelta(days=1)).replace(
                hour=0, minute=0, second=5, microsecond=0
            )
            wait_seconds = (tomorrow - now).total_seconds()
            logger.info("[ai] 额度将在 %.0f 秒后（UTC 明日 00:00）自动重置", wait_seconds)
            await asyncio.sleep(wait_seconds)
            self._quota_exhausted.clear()
            logger.info("[ai] 每日额度已自动重置，所有模型恢复正常使用")

    # ── 依赖自动安装 ─────────────────────────────────────────────────

    @staticmethod
    async def _ensure_aiohttp():
        if importlib.util.find_spec("aiohttp") is not None:
            return
        logger.info("[ai] aiohttp 未安装，正在自动安装...")
        loop = asyncio.get_running_loop()
        try:
            await loop.run_in_executor(
                None,
                lambda: subprocess.check_call(
                    [sys.executable, "-m", "pip", "install", "aiohttp",
                     "--quiet", "--disable-pip-version-check"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            )
            importlib.invalidate_caches()
            logger.info("[ai] aiohttp 安装完成")
        except subprocess.CalledProcessError as e:
            logger.error("[ai] aiohttp 自动安装失败: %s", e)

    # ── API 调用 ──────────────────────────────────────────────────────

    async def _query(self, user_content: str, model: str = None,
                     hide_suffix: bool = False,
                     system_prompt: str = None) -> str:
        """调用指定模型（不做降级），供 #ai both 等显式指定模型的场景使用。"""
        if importlib.util.find_spec("aiohttp") is None:
            return _ErrText("aiohttp 安装失败，请手动运行 pip install aiohttp")

        import aiohttp

        use_model = model or self._model
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type":  "application/json",
        }
        payload = {
            "model": use_model,
            "messages": [
                {"role": "system", "content": system_prompt or _SYSTEM_PROMPT},
                {"role": "user",   "content": user_content},
            ],
        }

        timeout = aiohttp.ClientTimeout(total=self._timeout)
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                data = await self._do_request(session, headers, payload, use_model)
        except asyncio.TimeoutError:
            return f"请求超时（{self._timeout}s），请稍后再试。"
        except Exception as e:
            logger.warning("[ai] 请求异常: %s", e)
            return f"请求失败: {e}"

        # 出错时直接返回提示（不降级）
        if isinstance(data, _ApiError):
            if data.kind == "quota":
                self._quota_exhausted.add(use_model)
                return f"[{use_model}] 今日额度已耗尽（1500 次/天），请明天再试。"
            return f"[{use_model}] {data.message}"

        return self._parse_response(data, use_model, hide_suffix)

    async def _query_with_fallback(self, user_content: str,
                                   hide_suffix: bool = False,
                                   system_prompt: str = None) -> str:
        """先用当前模型 self._model，失败（额度耗尽/限流/超时等）时按 _FALLBACK_CHAIN 依次降级。"""
        if importlib.util.find_spec("aiohttp") is None:
            return "aiohttp 安装失败，请手动运行 pip install aiohttp"

        import aiohttp

        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type":  "application/json",
        }

        # 候选列表：当前模型优先，再接回退链（去重）；已知耗尽的模型排到末尾
        ordered: list[str] = []
        for m in [self._model] + _FALLBACK_CHAIN:
            if m and m not in ordered:
                ordered.append(m)
        chain = [m for m in ordered if m not in self._quota_exhausted] + \
                [m for m in ordered if m in self._quota_exhausted]
        primary = ordered[0]

        timeout = aiohttp.ClientTimeout(total=self._timeout)
        last_error = "所有模型均不可用，请稍后再试。"
        # model -> 失败原因（用于降级提示）；已知耗尽的模型预先记上原因
        reasons: dict[str, str] = {m: "今日额度已耗尽" for m in ordered
                                   if m in self._quota_exhausted}

        async with aiohttp.ClientSession(timeout=timeout) as session:
            for use_model in chain:
                # 已耗尽的模型排在最后仍会尝试一次（可能已恢复）
                payload = {
                    "model": use_model,
                    "messages": [
                        {"role": "system", "content": system_prompt or _SYSTEM_PROMPT},
                        {"role": "user",   "content": user_content},
                    ],
                }
                try:
                    data = await self._do_request(session, headers, payload, use_model)
                except asyncio.TimeoutError:
                    last_error = f"请求超时（{self._timeout}s），请稍后再试。"
                    reasons[use_model] = f"请求超时（{self._timeout}s）"
                    continue
                except Exception as e:
                    logger.warning("[ai] 请求异常: %s", e)
                    last_error = f"请求失败: {e}"
                    reasons[use_model] = "请求失败"
                    continue

                if isinstance(data, _ApiError):
                    if data.kind == "key":
                        # key 无效，换模型也没用
                        return _ErrText(data.message)
                    if data.kind == "quota":
                        self._quota_exhausted.add(use_model)
                        logger.info("[ai] %s 今日额度耗尽，切换下一个模型", use_model)
                        reasons[use_model] = "今日额度已耗尽"
                        last_error = f"{use_model} 今日额度已耗尽，请明天再试。"
                    else:
                        reasons[use_model] = data.message.splitlines()[0]
                        last_error = data.message
                    continue

                # 成功
                self._quota_exhausted.discard(use_model)
                result = self._parse_response(data, use_model, hide_suffix)
                if not hide_suffix and use_model != primary:
                    why = reasons.get(primary, "不可用")
                    result += f"\n⚠️ {primary} {why}，已自动切换至 {use_model}"
                return result

        return _ErrText(last_error)

    @staticmethod
    def _strip_thought(text: str) -> str:
        """去除 Gemma 4 推理模型输出的 <thought>...</thought> 思考块。"""
        return re.sub(r"<thought>.*?</thought>\s*", "", text, flags=re.DOTALL).strip()

    def _parse_response(self, data: dict, use_model: str,
                        hide_suffix: bool) -> str:
        """从 API 响应 dict 中提取文本，附加模型/token 信息。"""
        try:
            raw     = data["choices"][0]["message"]["content"]
            content = self._strip_thought(raw)
            if not content:
                return "AI 返回了空回复。"
            if not hide_suffix:
                model_used = data.get("model", use_model)
                usage      = data.get("usage", {})
                tokens     = usage.get("total_tokens")
                suffix = f"\n\n\u2014 {model_used}"
                if tokens:
                    suffix += f"  ({tokens} tokens)"
                return content + suffix
            return content
        except (KeyError, IndexError, TypeError) as e:
            logger.warning("[ai] 解析响应失败: %s | raw: %s", e, str(data)[:300])
            return "解析 AI 响应失败，请查看日志。"

    async def _do_request(self, session, headers: dict, payload: dict, model: str):
        """发送请求，成功返回响应 dict，失败返回 _ApiError：
        - 每分钟限流（429 且 quotaId 不含 PerDay）：按 retryDelay 等待后重试一次，仍失败返回 rate。
        - 每日额度耗尽（quotaId 含 PerDay）：返回 quota，由上层决定是否降级。
        - API Key 无效（401，或 400/403 且含 API_KEY_INVALID）：返回 key。
        - 其他错误：返回 model / other。
        """
        for attempt in range(2):
            async with session.post(_API_URL, headers=headers, json=payload) as resp:
                if resp.status == 200:
                    return await resp.json(content_type=None)
                body = await resp.text()
                if resp.status == 401 or (
                    resp.status in (400, 403) and (
                        "API_KEY_INVALID" in body or "API key not valid" in body
                    )
                ):
                    logger.warning("[ai] API Key 无效: %s", body[:200])
                    return _ApiError("key", "Gemini API Key 无效或已过期，请用 #ai key <key> 重新设置。")
                if resp.status == 429:
                    is_daily, retry_delay = _parse_429(body)
                    if is_daily:
                        logger.info("[ai] %s 每日额度已耗尽", model)
                        return _ApiError("quota", "今日额度已耗尽")
                    # 普通速率限制：等待后重试一次
                    if attempt == 0:
                        if retry_delay is None:
                            retry_after = resp.headers.get("Retry-After", "")
                            retry_delay = float(retry_after) if retry_after.isdigit() else 10
                        wait = min(max(retry_delay, 1.0), _RATE_WAIT_MAX)
                        logger.info("[ai] %s 触发每分钟限流，%.0fs 后自动重试...", model, wait)
                        await asyncio.sleep(wait)
                        continue
                    return _ApiError("rate", "触发速率限制，请稍后再试")
                logger.warning("[ai] API 返回 %d: %s", resp.status, body[:200])
                if resp.status == 404:
                    return _ApiError("model", (
                        f"模型不存在：{model}\n"
                        "请用 #ai model <正确的模型ID> 更换。\n"
                        "可选：gemma-4-26b-a4b-it / gemma-4-31b-it"
                    ))
                if resp.status == 403:
                    return _ApiError("other", "API 无权限（HTTP 403），请检查 Key 的权限设置")
                return _ApiError("other", f"API 错误（HTTP {resp.status}），请查看日志。")
        return _ApiError("other", "请求失败，请稍后再试。")
