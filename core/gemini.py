"""
core.gemini —— Gemini（OpenAI 兼容接口）共享请求工具

供 diss / xqs / sm 等插件共用：
  - 每次请求时从 kv（ns="ai"）读取 api_key / model，#ai key / #ai model 修改后无需重启即生效
  - 保留用户配置的模型，仅对已知的旧 OpenRouter 模型 ID（含 "/" 或 ":"）回退到默认模型
  - 每次 HTTP 请求单独计时（ClientTimeout 按单次请求生效，不与 429 重试等待共享）
  - 出错时抛出 GeminiError（携带适合展示给用户的简短中文说明），不再以字符串形式返回
  - 不在运行时 pip 安装 aiohttp；缺失时抛出 GeminiError 提示手动安装
"""
import asyncio
import importlib.util
import logging
import os
import re

logger = logging.getLogger(__name__)

API_URL         = "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
DEFAULT_MODEL   = "gemma-4-26b-a4b-it"
DEFAULT_TIMEOUT = 60
TG_MAX_LEN      = 4096
CHUNK_LEN       = 4000

NO_KEY_TIP = "未配置 API Key，请先发送：#ai key <your_gemini_api_key>"


class GeminiError(Exception):
    """请求或解析失败；str(e) 为可直接展示给用户的简短说明。"""


# ── 配置 ──────────────────────────────────────────────────────────────

def _is_legacy_model(model: str) -> bool:
    """旧 OpenRouter 模型 ID 形如 'google/gemma-3-27b-it:free'，Gemini 接口不认。"""
    return "/" in model or ":" in model


def resolve_model(raw_model: str, tag: str = "gemini") -> str:
    raw_model = (raw_model or "").strip()
    if not raw_model:
        return DEFAULT_MODEL
    if _is_legacy_model(raw_model):
        logger.info("[%s] 检测到旧 model ID（%s），已自动切换为 %s", tag, raw_model, DEFAULT_MODEL)
        return DEFAULT_MODEL
    return raw_model


async def get_api_key(db) -> str:
    try:
        db_key = await db.kv_get("ai", "api_key")
    except Exception as e:  # 数据库异常时退回环境变量
        logger.warning("[gemini] 读取 api_key 失败: %s", e)
        db_key = None
    return (db_key or os.getenv("GEMINI_API_KEY", "")).strip()


async def get_model(db, tag: str = "gemini") -> str:
    try:
        db_model = await db.kv_get("ai", "model")
    except Exception as e:
        logger.warning("[gemini] 读取 model 失败: %s", e)
        db_model = None
    return resolve_model(db_model or os.getenv("GEMINI_MODEL", DEFAULT_MODEL), tag)


def get_timeout(default: int = DEFAULT_TIMEOUT) -> int:
    try:
        return int(os.getenv("GEMINI_TIMEOUT", str(default)))
    except ValueError:
        return default


def aiohttp_available() -> bool:
    return importlib.util.find_spec("aiohttp") is not None


# ── 请求 ──────────────────────────────────────────────────────────────

def strip_thought(text: str) -> str:
    """去除 Gemma 4 推理模型输出的 <thought>...</thought> 思考块。"""
    return re.sub(r"<thought>.*?</thought>\s*", "", text or "", flags=re.DOTALL).strip()


async def query(
    db,
    system_prompt: str,
    user_content: str,
    *,
    tag: str = "gemini",
    timeout: int | None = None,
    quota_msg: str = "今日额度已耗尽，请稍后再试。",
) -> str:
    """
    调用 Gemini，返回去除思考块后的回复文本。
    任何失败都抛出 GeminiError（消息为简短中文说明）。
    """
    try:
        import aiohttp
    except ImportError:
        raise GeminiError("aiohttp 未安装，请手动运行 pip install aiohttp")

    api_key = await get_api_key(db)
    if not api_key:
        raise GeminiError(NO_KEY_TIP)
    model = await get_model(db, tag)
    per_req = timeout if timeout is not None else get_timeout()

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type":  "application/json",
    }
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user",   "content": user_content},
        ],
    }

    try:
        async with aiohttp.ClientSession() as session:
            data = await _do_request(
                session, headers, payload,
                timeout=aiohttp.ClientTimeout(total=per_req),
                model=model, tag=tag, quota_msg=quota_msg,
            )
    except GeminiError:
        raise
    except asyncio.TimeoutError:
        raise GeminiError(f"请求超时（{per_req}s），请稍后再试。")
    except Exception as e:
        logger.warning("[%s] 请求异常: %s", tag, e)
        raise GeminiError(f"请求失败: {e}")

    try:
        raw = data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as e:
        logger.warning("[%s] 解析响应失败: %s | raw: %s", tag, e, str(data)[:300])
        raise GeminiError("解析 AI 响应失败，请查看日志。")
    content = strip_thought(raw)
    if not content:
        raise GeminiError("AI 返回了空回复。")
    return content


async def _do_request(session, headers, payload, *, timeout, model, tag, quota_msg):
    """发送请求，429 时自动等待重试一次；每次请求单独计时。"""
    for attempt in range(2):
        async with session.post(API_URL, headers=headers, json=payload, timeout=timeout) as resp:
            if resp.status == 401:
                raise GeminiError("Gemini API Key 无效或已过期，请重新设置。")
            if resp.status == 429:
                if attempt == 0:
                    retry_after = resp.headers.get("Retry-After", "")
                    wait = int(retry_after) if retry_after.isdigit() else 10
                    wait = min(wait, 30)
                    logger.info("[%s] 触发速率限制，%ds 后重试...", tag, wait)
                else:
                    raise GeminiError(quota_msg)
            elif resp.status == 404:
                raise GeminiError(f"模型不存在：{model}，请用 #ai model <id> 更换。")
            elif resp.status != 200:
                raise GeminiError(f"API 错误（HTTP {resp.status}）")
            else:
                return await resp.json(content_type=None)
        # 在响应上下文之外等待，释放连接
        await asyncio.sleep(wait)
    raise GeminiError("请求失败，请稍后再试。")


# ── Telegram 辅助 ─────────────────────────────────────────────────────

def split_text(text: str, limit: int = CHUNK_LEN) -> list[str]:
    """按 ≤limit 字符切分，尽量在换行处断开。"""
    text = text or ""
    if len(text) <= limit:
        return [text]
    chunks = []
    while len(text) > limit:
        cut = text.rfind("\n", 0, limit)
        if cut < limit // 2:
            cut = limit
        chunks.append(text[:cut])
        text = text[cut:].lstrip("\n")
    if text:
        chunks.append(text)
    return chunks


async def send_long(client, chat_id, text: str, reply_to=None) -> list:
    """发送可能超过 4096 字符的文本；第一段回复 reply_to，返回所有已发送消息。"""
    sent = []
    for i, chunk in enumerate(split_text(text)):
        msg = await client.send_message(chat_id, chunk, reply_to=reply_to if i == 0 else None)
        sent.append(msg)
    return sent


async def safe_delete(msg) -> None:
    if msg is None:
        return
    try:
        await msg.delete()
    except Exception:
        pass


async def show_error(tip, text: str, delay: float = 5) -> None:
    """把临时提示改为错误信息，稍后删除（不以用户身份公开发送错误）。"""
    if tip is None:
        return
    try:
        await tip.edit(text[:CHUNK_LEN])
    except Exception:
        pass
    await asyncio.sleep(delay)
    await safe_delete(tip)


async def temp_tip(client, chat_id, text: str, delay: float = 5) -> None:
    """发送一条临时提示，delay 秒后删除。"""
    try:
        tip = await client.send_message(chat_id, text)
    except Exception:
        return
    await asyncio.sleep(delay)
    await safe_delete(tip)
