"""
插件: ban —— 回复某条消息发 #b，删除该用户全部消息 + 踢出群 + 举报广告

用法:
  在群组内回复目标用户的消息，再发 #b

流程:
  1. 举报广告/垃圾信息（先举报，消息删除后就无法举报了）
  2. 删除目标用户在该群的全部消息（需管理员权限）
     - 超级群组：channels.DeleteParticipantHistoryRequest 一次清空，失败回退批量删除
  3. 踢出群组（ban + unban，不永久封禁群，只是踢出）
  不会对自己或群管理员执行。
"""
import asyncio
import logging
import re

from telethon import events, errors
from telethon.tl.functions.channels import EditBannedRequest, DeleteParticipantHistoryRequest
from telethon.tl.functions.messages import ReportRequest, DeleteChatUserRequest
from telethon.tl.types import Channel, ChatBannedRights, InputReportReasonSpam

from core.plugin_base import BasePlugin

logger = logging.getLogger(__name__)

_FLOOD_MAX_WAIT = 300   # 单次 FloodWait 最长等待（秒）
_FLOOD_RETRIES  = 3     # 每批最多重试次数


class BanPlugin(BasePlugin):
    name        = "ban"
    description = "#b 删除全部消息 + 踢出群 + 举报广告（需管理员权限）"
    version     = "1.0.0"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._me_id: int = 0

    async def on_startup(self):
        try:
            self._me_id = (await self.client.get_me()).id
        except Exception as e:
            logger.warning("[ban] get_me 失败: %s", e)
        logger.info("[ban] 插件就绪")

    async def _get_me_id(self) -> int:
        if not self._me_id:
            self._me_id = (await self.client.get_me()).id
        return self._me_id

    async def setup(self):
        prefix = re.escape(self.config.get("CMD_PREFIX", "#"))

        @self.client.on(events.NewMessage(
            outgoing=True,
            pattern=rf"(?i)^{prefix}b$"
        ))
        async def handler(event):
            if not event.is_group:
                return
            if not event.reply_to_msg_id:
                return

            try:
                await event.delete()
            except Exception:
                pass

            try:
                replied = await event.get_reply_message()
            except Exception as e:
                logger.warning("[ban] 获取被回复消息失败: %s", e)
                return

            target = replied.sender_id
            if not target:
                return

            chat_id = event.chat_id

            # ── 0. 安全检查：不处理自己 / 管理员 ──────────────
            try:
                me_id = await self._get_me_id()
            except Exception as e:
                logger.warning("[ban] 获取自身信息失败: %s", e)
                return
            if target == chat_id:
                # 匿名管理员 / 以群身份发言
                await self._tip(chat_id, "目标是群管理员，已取消")
                return
            if target == me_id or replied.out:
                await self._tip(chat_id, "不能对自己执行 #b")
                return
            try:
                entity = await self.client.get_entity(chat_id)
            except Exception as e:
                logger.warning("[ban] 获取群组失败: %s", e)
                return
            try:
                perms = await self.client.get_permissions(entity, target)
                if perms and (perms.is_admin or perms.is_creator):
                    await self._tip(chat_id, "目标是群管理员，已取消")
                    return
            except Exception as e:
                # 目标可能已退群等，无法判断时继续
                logger.info("[ban] 无法判断目标是否管理员: %s", e)

            tip = await self.client.send_message(chat_id, "处理中...")

            # ── 1. 举报广告（先举报，删除后就无法举报） ────────
            reported = await self._report(entity, replied)

            # ── 2. 删除目标用户的全部消息 ──────────────────────
            deleted, skipped = await self._delete_user_messages(entity, target, tip)

            # ── 3. 踢出群组 ────────────────────────────────────
            kicked = await self._kick(entity, target)

            # ── 4. 汇报结果 ────────────────────────────────────
            lines = ["**处理结果**", ""]
            del_text = f"{deleted} 条" if deleted >= 0 else "失败"
            if isinstance(skipped, int) and skipped > 0:
                del_text += f"（{skipped} 条无权限跳过）"
            lines.append(f"删除消息：{del_text}")
            lines.append(f"踢出群组：{'成功' if kicked else '失败（可能权限不足）'}")
            lines.append(f"举报广告：{'成功' if reported else '失败'}")

            await tip.edit("\n".join(lines))
            await asyncio.sleep(5)
            try:
                await tip.delete()
            except Exception:
                pass

    # ── 核心方法 ──────────────────────────────────────────────

    async def _delete_user_messages(self, entity, user_id: int, tip) -> tuple[int, int]:
        """删除目标用户在群内的全部消息，返回 (删除数量, 跳过数量)，失败返回 (-1, 0)。"""
        # 超级群组：一次请求清空该用户的全部历史
        if isinstance(entity, Channel):
            try:
                participant = await self.client.get_input_entity(user_id)
                count = 0
                while True:
                    try:
                        res = await self.client(DeleteParticipantHistoryRequest(
                            channel=entity, participant=participant,
                        ))
                    except errors.FloodWaitError as e:
                        if e.seconds > _FLOOD_MAX_WAIT:
                            raise
                        logger.warning("[ban] FloodWait，等待 %ss", e.seconds + 1)
                        await asyncio.sleep(e.seconds + 1)
                        continue
                    count += res.pts_count
                    if not res.offset:
                        break
                return count, 0
            except Exception as e:
                logger.warning("[ban] DeleteParticipantHistory 失败，回退批量删除: %s", e)

        ids = []
        try:
            async for msg in self.client.iter_messages(entity, from_user=user_id):
                ids.append(msg.id)
        except Exception as e:
            logger.warning("[ban] 拉取用户消息失败: %s", e)
            return -1, 0

        if not ids:
            return 0, 0

        deleted = 0
        skipped = 0
        total = len(ids)
        for i in range(0, total, 100):
            batch = ids[i:i + 100]
            attempt = 0
            while True:
                try:
                    await self.client.delete_messages(entity, batch)
                    deleted += len(batch)
                    break
                except errors.FloodWaitError as e:
                    attempt += 1
                    if attempt > _FLOOD_RETRIES or e.seconds > _FLOOD_MAX_WAIT:
                        logger.warning("[ban] FloodWait %ss 超出上限，跳过本批", e.seconds)
                        skipped += len(batch)
                        break
                    logger.warning("[ban] FloodWait，等待 %ss 后重试", e.seconds + 1)
                    await asyncio.sleep(e.seconds + 1)
                except errors.MessageDeleteForbiddenError:
                    skipped += len(batch)
                    break
                except Exception as e:
                    logger.warning("[ban] 批量删除失败: %s", e)
                    skipped += len(batch)
                    break
            # 超过一批时更新进度
            if total > 100:
                try:
                    await tip.edit(f"删除消息中... {deleted + skipped}/{total}")
                except Exception:
                    pass
                await asyncio.sleep(0.5)

        return deleted, skipped

    async def _kick(self, entity, user_id: int) -> bool:
        """踢出用户，兼容超级群组和普通群。"""
        try:
            if isinstance(entity, Channel):
                # 超级群组 / 频道：用 EditBannedRequest
                await self.client(EditBannedRequest(
                    channel=entity,
                    participant=user_id,
                    banned_rights=ChatBannedRights(
                        until_date=None,
                        view_messages=True,
                    ),
                ))
                await asyncio.sleep(0.5)
                # 解封（踢出效果）
                await self.client(EditBannedRequest(
                    channel=entity,
                    participant=user_id,
                    banned_rights=ChatBannedRights(until_date=None),
                ))
            else:
                # 普通群组：DeleteChatUserRequest 需要正数 chat_id（entity.id）
                await self.client(DeleteChatUserRequest(
                    chat_id=entity.id,
                    user_id=await self.client.get_input_entity(user_id),
                ))
            return True
        except Exception as e:
            logger.warning("[ban] 踢出用户失败: %s", e)
            return False

    async def _tip(self, chat_id: int, text: str, delay: int = 3):
        try:
            msg = await self.client.send_message(chat_id, text)
            await asyncio.sleep(delay)
            await msg.delete()
        except Exception:
            pass

    async def _report(self, peer, msg) -> bool:
        """举报该消息为广告/垃圾信息。"""
        try:
            await self.client(ReportRequest(
                peer=peer,
                id=[msg.id],
                reason=InputReportReasonSpam(),
                message="",
            ))
            return True
        except Exception as e:
            logger.warning("[ban] 举报失败: %s", e)
            return False
