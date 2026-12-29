"""
插件: lsp —— 从配置的频道随机发送套图/视频（带遮罩）

用法:
  #lsp              —— 从已配置频道随机发一张图/视频（带遮罩）
  #lsp add <频道> [频道2] ...   —— 添加频道（支持批量，空格 / , / ，分隔）
  #lsp del <频道> [频道2] ...   —— 删除频道（支持批量，空格 / , / ，分隔）
  #lsp list         —— 查看已配置的频道列表
"""
import asyncio
import json
import logging
import os
import random
import re
import shutil
import tempfile
from pathlib import Path

from telethon import events, utils
from telethon.errors import FloodWaitError
from telethon.tl.functions.messages import UploadMediaRequest
from telethon.tl.types import (
    InputMessagesFilterPhotoVideo,
    MessageMediaPhoto, MessageMediaDocument,
    InputMediaPhoto, InputMediaDocument,
    InputMediaUploadedPhoto, InputMediaUploadedDocument,
    InputPhoto, InputDocument,
)

from core.plugin_base import BasePlugin

logger = logging.getLogger(__name__)

# 配置文件按项目根目录定位，不依赖进程工作目录
_CONFIG_FILE = Path(__file__).resolve().parent.parent / "data" / "lsp_channels.json"
_ALBUM_CHUNK      = 10    # Telegram 单组最多 10 张，超出自动分批
_FETCH_WINDOW     = 30    # 随机偏移后拉取的消息窗口大小
_SESSION_TIME_GAP = 180   # 同一套图会话的最大时间间隔（秒，用于合并分批发送的套图）
_SESSION_ID_GAP   = 5     # 同一套图会话的最大消息 ID 间隔
_ALBUM_NEIGHBOR   = 10    # 补全相册时向前/向后查找的消息 ID 范围
_FLOOD_MAX_WAIT   = 300   # FloodWait 最多等待秒数


def _normalize_channel(raw: str) -> str | int:
    """
    统一化频道标识符：
      https://t.me/example        →  example
      https://t.me/example/123    →  example
      https://t.me/s/example      →  example
      https://t.me/+AbCd / joinchat/AbCd →  https://t.me/+AbCd（邀请链接原样保留）
      https://t.me/c/123456/789   →  -100123456（int）
      -100123456                  →  -100123456（int）
      @example / example/ / ?query →  example
    """
    raw = raw.strip()
    # 去掉 ?query / #fragment
    raw = re.split(r"[?#]", raw, maxsplit=1)[0].strip()
    # 纯数字 ID（含 -100 前缀）
    if re.fullmatch(r"-?\d+", raw):
        return int(raw)

    m = re.match(r"^(?:https?://)?(?:www\.)?(?:t\.me|telegram\.me|telegram\.dog)/(.*)$",
                 raw, re.IGNORECASE)
    if m:
        path = [seg for seg in m.group(1).split("/") if seg]
        if not path:
            return ""
        first = path[0]
        # 邀请链接
        if first.startswith("+"):
            return f"https://t.me/{first}"
        if first.lower() == "joinchat" and len(path) > 1:
            return f"https://t.me/+{path[1]}"
        # 私有频道链接 t.me/c/<id>/<msg>
        if first.lower() == "c" and len(path) > 1 and path[1].isdigit():
            return int(f"-100{path[1]}")
        # 网页预览 t.me/s/<name>
        if first.lower() == "s" and len(path) > 1:
            first = path[1]
        raw = first
    else:
        raw = raw.rstrip("/")

    # 去掉开头 @
    return raw.lstrip("@")


def _ch_key(ch) -> str:
    """去重用的键：用户名大小写不敏感"""
    return ch.lower() if isinstance(ch, str) else str(ch)


class LspPlugin(BasePlugin):
    name        = "lsp"
    description = "#lsp 从配置频道随机发送带遮罩的图片/视频"
    version     = "1.0.0"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._channels: list[str] = []

    async def on_startup(self):
        self._load_config()
        logger.info("[lsp] 插件就绪，已配置 %d 个频道", len(self._channels))

    async def setup(self):
        prefix = re.escape(self.config.get("CMD_PREFIX", "#"))
        cmd_re = re.compile(rf"^{prefix}lsp(?:\s+(.*))?$", re.IGNORECASE)

        @self.client.on(events.NewMessage(outgoing=True))
        async def handler(event):
            text = (event.raw_text or "").strip()
            m = cmd_re.match(text)
            if not m:
                return

            try:
                await event.delete()
            except Exception:
                pass

            raw_args = (m.group(1) or "").strip()
            parts = raw_args.split(maxsplit=1)
            action = parts[0].lower() if parts else ""
            target = parts[1].strip() if len(parts) > 1 else ""

            if action == "add":
                await self._cmd_add(event.chat_id, target)
            elif action == "del":
                await self._cmd_del(event.chat_id, target)
            elif action == "list":
                await self._cmd_list(event.chat_id)
            else:
                # 无子命令 → 随机发送
                await self._cmd_send(event.chat_id)

    # ── 子命令 ────────────────────────────────────────────────

    async def _cmd_add(self, chat_id: int, raw: str):
        if not raw:
            await self._tip(chat_id, "用法：`#lsp add @ch1 @ch2`")
            return

        # 支持空格或逗号分隔的多个频道
        raws = [s for s in re.split(r"[\s,，]+", raw) if s]
        ok_list, fail_list, dup_list = [], [], []

        existing_keys = {_ch_key(c) for c in self._channels}
        existing_ids = await self._resolve_ids(self._channels)

        for r in raws:
            ch = _normalize_channel(r)
            if ch == "":
                fail_list.append(f"`{r}`（无法识别）")
                continue
            if _ch_key(ch) in existing_keys:
                dup_list.append(ch)
                continue
            try:
                entity = await self.client.get_entity(ch)
            except Exception as e:
                fail_list.append(f"`{ch}`（{e}）")
                continue
            # 同一实体的不同写法（用户名 / 数字 ID / 链接）视为重复
            eid = utils.get_peer_id(entity)
            if eid in existing_ids:
                dup_list.append(ch)
                continue
            # 邀请链接不能长期作为标识，优先存用户名，否则存数字 ID
            if isinstance(ch, str) and ch.startswith("https://t.me/+"):
                ch = getattr(entity, "username", None) or eid
            self._channels.append(ch)
            existing_keys.add(_ch_key(ch))
            existing_ids.add(eid)
            ok_list.append(ch)

        if ok_list:
            self._save_config()

        lines = []
        if ok_list:
            lines.append(f"已添加 {len(ok_list)} 个频道：" + "、".join(f"`{c}`" for c in ok_list))
        if dup_list:
            lines.append("已存在，跳过：" + "、".join(f"`{c}`" for c in dup_list))
        if fail_list:
            lines.append("添加失败：" + "、".join(fail_list))
        lines.append(f"\n当前共 {len(self._channels)} 个频道")
        await self._tip(chat_id, "\n".join(lines), delay=6)

    async def _cmd_del(self, chat_id: int, raw: str):
        if not raw:
            await self._tip(chat_id, "用法：`#lsp del @ch1 @ch2`")
            return

        raws = [s for s in re.split(r"[\s,，]+", raw) if s]
        ok_list, miss_list = [], []

        for r in raws:
            ch = _normalize_channel(r)
            key = _ch_key(ch)
            match = next((c for c in self._channels if _ch_key(c) == key), None)
            if match is not None:
                self._channels.remove(match)
                ok_list.append(match)
            else:
                miss_list.append(ch)

        if ok_list:
            self._save_config()

        lines = []
        if ok_list:
            lines.append(f"已移除 {len(ok_list)} 个频道：" + "、".join(f"`{c}`" for c in ok_list))
        if miss_list:
            lines.append("不在列表，跳过：" + "、".join(f"`{c}`" for c in miss_list))
        lines.append(f"\n当前共 {len(self._channels)} 个频道")
        await self._tip(chat_id, "\n".join(lines))

    async def _cmd_list(self, chat_id: int):
        if not self._channels:
            await self._tip(chat_id, "尚未配置频道\n使用 `#lsp add @频道名` 添加")
            return

        lines = ["**频道列表**", ""]
        for i, ch in enumerate(self._channels, 1):
            lines.append(f"  {i}. `{ch}`")
        lines.append(f"\n共 {len(self._channels)} 个频道")
        await self._tip(chat_id, "\n".join(lines), delay=8)

    async def _cmd_send(self, chat_id: int):
        if not self._channels:
            await self._tip(chat_id, "尚未配置频道\n请先使用 `#lsp add @频道名` 添加")
            return

        tip = await self.client.send_message(chat_id, "随机抽取中...")

        channels = self._channels.copy()
        random.shuffle(channels)

        chosen_album: list | None = None

        for ch in channels:
            try:
                # 获取该频道图片/视频消息总数
                sample = await self._flood_retry(lambda: self.client.get_messages(
                    ch, limit=0, filter=InputMessagesFilterPhotoVideo
                ))
                total = getattr(sample, "total", 0)
                if not total:
                    continue

                # 随机偏移，真正从全历史中随机抽取
                offset = random.randint(0, max(0, total - _FETCH_WINDOW))

                msgs = list(await self._flood_retry(lambda: self.client.get_messages(
                    ch,
                    limit=_FETCH_WINDOW,
                    add_offset=offset,
                    filter=InputMessagesFilterPhotoVideo,
                )) or [])

                # 过滤转发消息（频道广告通常是从其他频道转发来的）
                own_msgs = [m for m in msgs if m.fwd_from is None]
                pool = own_msgs if own_msgs else msgs

                albums = self._group_albums(pool)
                albums = self._merge_session_albums(albums)
                if albums:
                    chosen_album = random.choice(albums)
                    # 随机窗口可能把相册截断，向两侧补全同 grouped_id 的消息
                    chosen_album = await self._complete_album(ch, chosen_album)
                    break
            except Exception as e:
                logger.warning("[lsp] 获取频道 %s 消息失败: %s", ch, e)
                continue

        if not chosen_album:
            await tip.edit("未找到可用图片或视频，请检查频道配置")
            await asyncio.sleep(4)
            try:
                await tip.delete()
            except Exception:
                pass
            return

        count = len(chosen_album)
        if count > 1:
            groups = (count + _ALBUM_CHUNK - 1) // _ALBUM_CHUNK
            label = f"套图 {count} 张，分 {groups} 组发送" if groups > 1 else f"套图 {count} 张"
        else:
            label = "单张图/视频"

        await tip.edit(f"发送中（{label}）...")

        try:
            if count > 1:
                await self._send_album(chat_id, chosen_album)
            else:
                await self._send_spoiler_batch(chat_id, chosen_album)
            try:
                await tip.delete()
            except Exception:
                pass
        except Exception as e:
            logger.error("[lsp] 发送失败: %s", e)
            try:
                await tip.edit(f"发送失败：{e}")
            except Exception:
                pass
            await asyncio.sleep(4)
            try:
                await tip.delete()
            except Exception:
                pass

    # ── 工具方法 ──────────────────────────────────────────────

    async def _flood_retry(self, factory):
        """执行协程；遇到 FloodWait 时等待（最多 300 秒）后重试一次。"""
        try:
            return await factory()
        except FloodWaitError as e:
            wait = min(int(getattr(e, "seconds", 0) or 0), _FLOOD_MAX_WAIT) + 1
            logger.warning("[lsp] 触发 FloodWait，等待 %d 秒后重试", wait)
            await asyncio.sleep(wait)
            return await factory()

    async def _resolve_ids(self, channels: list) -> set[int]:
        """把已配置频道解析成 peer id 集合（用于去重，解析失败的忽略）"""
        ids: set[int] = set()
        for c in channels:
            try:
                ids.add(utils.get_peer_id(await self.client.get_entity(c)))
            except Exception:
                if isinstance(c, int):
                    ids.add(c)
        return ids

    async def _complete_album(self, ch, album: list) -> list:
        """补全被随机窗口截断的相册：按 grouped_id 拉取前后相邻消息。"""
        gids = {m.grouped_id for m in album if getattr(m, "grouped_id", None)}
        if not gids:
            return album
        lo = min(m.id for m in album) - _ALBUM_NEIGHBOR
        hi = max(m.id for m in album) + _ALBUM_NEIGHBOR
        try:
            ids = list(range(max(1, lo), hi + 1))
            around = await self._flood_retry(lambda: self.client.get_messages(ch, ids=ids))
        except Exception as e:
            logger.warning("[lsp] 补全相册失败，使用已获取部分: %s", e)
            return album
        by_id = {m.id: m for m in album}
        for m in around or []:
            if (m is not None and getattr(m, "grouped_id", None) in gids
                    and isinstance(m.media, (MessageMediaPhoto, MessageMediaDocument))):
                by_id.setdefault(m.id, m)
        return sorted(by_id.values(), key=lambda m: m.id)

    async def _send_album(self, chat_id: int, msgs: list):
        """
        分批发送套图（每批最多 10 张）。
        每批独立处理：遮罩发送失败时重新上传并带遮罩发送（绝不回退为无遮罩），
        仍失败则抛出异常由上层报告。批次间等待 1 秒，避免触发 FloodWait。
        """
        total = len(msgs)
        errors = []
        for idx, i in enumerate(range(0, total, _ALBUM_CHUNK)):
            if idx > 0:
                await asyncio.sleep(1)  # 批次间间隔，避免 FloodWait
            chunk_msgs = msgs[i:i + _ALBUM_CHUNK]
            try:
                await self._send_spoiler_batch(chat_id, chunk_msgs)
            except Exception as e:
                logger.error("[lsp] 第 %d 组发送失败: %s", idx + 1, e)
                errors.append(f"第 {idx + 1} 组：{e}")
        if errors:
            raise RuntimeError("；".join(errors))

    async def _send_spoiler_batch(self, chat_id: int, msgs: list):
        """带遮罩发送一组（1~10 条）媒体；引用失效等错误时重新上传，仍带遮罩。"""
        files = [self._to_spoiler(m.media) for m in msgs]
        if any(f is None for f in files):
            raise RuntimeError("存在不支持遮罩的媒体")
        payload = files if len(files) > 1 else files[0]
        try:
            await self._flood_retry(lambda: self.client.send_file(chat_id, file=payload))
            return
        except Exception as e:
            logger.warning("[lsp] 遮罩发送失败，改为重新上传后带遮罩发送: %s", e)

        uploaded = []
        for m in msgs:
            uploaded.append(await self._reupload_spoiler(chat_id, m))
        payload = uploaded if len(uploaded) > 1 else uploaded[0]
        await self._flood_retry(lambda: self.client.send_file(chat_id, file=payload))

    async def _reupload_spoiler(self, chat_id: int, msg):
        """下载媒体后重新上传，返回带 spoiler=True 的 InputMedia。"""
        tmpdir = tempfile.mkdtemp(prefix="lsp_")
        try:
            path = await self.client.download_media(msg, file=tmpdir + os.sep)
            if not path:
                raise RuntimeError("下载媒体失败")
            handle = await self.client.upload_file(path)
            if isinstance(msg.media, MessageMediaPhoto):
                r = await self._flood_retry(lambda: self.client(UploadMediaRequest(
                    peer=chat_id, media=InputMediaUploadedPhoto(file=handle),
                )))
                return InputMediaPhoto(id=utils.get_input_photo(r.photo), spoiler=True)
            d = msg.media.document
            r = await self._flood_retry(lambda: self.client(UploadMediaRequest(
                peer=chat_id,
                media=InputMediaUploadedDocument(
                    file=handle,
                    mime_type=d.mime_type or "application/octet-stream",
                    attributes=list(d.attributes or []),
                    nosound_video=True,
                ),
            )))
            return InputMediaDocument(id=utils.get_input_document(r.document), spoiler=True)
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    @staticmethod
    def _group_albums(msgs: list) -> list[list]:
        """
        将消息按 grouped_id 分组：
          有 grouped_id → 属于同一套图（Telegram 原生相册）
          无 grouped_id → 单张/视频，各自独立
        返回按第一条消息 ID 排序的 list[list[msg]]。
        """
        groups: dict[int, list] = {}
        singles: list[list] = []
        for msg in msgs:
            gid = getattr(msg, "grouped_id", None)
            if gid is not None:
                groups.setdefault(gid, []).append(msg)
            else:
                singles.append([msg])
        result: list[list] = [sorted(g, key=lambda m: m.id) for g in groups.values()]
        result.extend(singles)
        # 按首条消息 ID 排序，确保 _merge_session_albums 能正确判断相邻关系
        result.sort(key=lambda g: g[0].id)
        return result

    @staticmethod
    def _merge_session_albums(albums: list[list]) -> list[list]:
        """
        将相邻的多图相册合并为"发图会话"：
          若两个相邻多图相册的 ID 间隔 <= SESSION_ID_GAP
          且发送时间间隔 <= SESSION_TIME_GAP，则视为同一套图。
        单张（无 grouped_id）不参与合并，始终独立。
        """
        if not albums:
            return albums

        result: list[list] = []
        current = albums[0]

        for nxt in albums[1:]:
            # 两者都必须是多图相册才合并
            if len(current) > 1 and len(nxt) > 1:
                last_msg  = current[-1]
                first_msg = nxt[0]
                id_gap    = first_msg.id - last_msg.id
                t_last    = getattr(last_msg,  "date", None)
                t_first   = getattr(first_msg, "date", None)
                time_ok   = (
                    t_last and t_first and
                    abs((t_first - t_last).total_seconds()) <= _SESSION_TIME_GAP
                )
                if id_gap <= _SESSION_ID_GAP and time_ok:
                    current = current + nxt
                    continue
            result.append(current)
            current = nxt

        result.append(current)
        return result

    @staticmethod
    def _to_spoiler(media):
        """将已有媒体对象包装为带遮罩的 InputMedia。"""
        try:
            if isinstance(media, MessageMediaPhoto):
                p = media.photo
                return InputMediaPhoto(
                    id=InputPhoto(id=p.id, access_hash=p.access_hash,
                                  file_reference=p.file_reference),
                    spoiler=True,
                )
            if isinstance(media, MessageMediaDocument):
                d = media.document
                return InputMediaDocument(
                    id=InputDocument(id=d.id, access_hash=d.access_hash,
                                     file_reference=d.file_reference),
                    spoiler=True,
                )
        except Exception:
            pass
        # 无法构造遮罩媒体时返回 None，调用方不得无遮罩发送
        return None

    async def _tip(self, chat_id: int, text: str, delay: int = 5):
        """发送临时提示消息，delay 秒后自动删除。"""
        msg = await self.client.send_message(chat_id, text)
        await asyncio.sleep(delay)
        try:
            await msg.delete()
        except Exception:
            pass

    # ── 配置持久化 ────────────────────────────────────────────

    def _save_config(self):
        tmp = None
        try:
            _CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
            # 原子写入：先写临时文件再替换，避免中途崩溃损坏配置
            fd, tmp = tempfile.mkstemp(dir=_CONFIG_FILE.parent, prefix=".lsp_", suffix=".tmp")
            with os.fdopen(fd, "w", encoding="utf-8") as fp:
                json.dump({"channels": self._channels}, fp, ensure_ascii=False, indent=2)
                fp.flush()
                os.fsync(fp.fileno())
            os.replace(tmp, _CONFIG_FILE)
            tmp = None
        except Exception as e:
            logger.warning("[lsp] 保存配置失败: %s", e)
        finally:
            if tmp:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass

    def _load_config(self):
        try:
            if _CONFIG_FILE.exists():
                data = json.loads(_CONFIG_FILE.read_text(encoding="utf-8"))
                self._channels = list(data.get("channels", []))
        except Exception as e:
            logger.warning("[lsp] 加载配置失败: %s", e)
