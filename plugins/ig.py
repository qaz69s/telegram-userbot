"""
插件: ig —— 从配置的 Instagram 账号随机发送视频

用法:
  #ig                    —— 从已配置账号随机发一条视频
  #ig login <用户名> <密码>  —— 登录 Instagram（首次使用时配置）
  #ig logout             —— 退出登录并清除凭据
  #ig add <账号> ...      —— 添加 Instagram 账号（支持批量）
  #ig del <账号> ...      —— 删除账号（支持批量）
  #ig list               —— 查看已配置的账号列表
"""
from __future__ import annotations

import asyncio
import html
import json
import logging
import os
import random
import re
import shutil
import tempfile
import time
from pathlib import Path

from telethon import events
from telethon.errors import FloodWaitError

from core.plugin_base import BasePlugin

logger = logging.getLogger(__name__)

# 旧版（所有账号共用）的文件路径；新版按 Telegram 账号 ID 分目录存放，
# 首次启动时若新路径不存在会从旧路径复制一份，平滑迁移。
_LEGACY_CONFIG_FILE  = Path("data/ig_accounts.json")
_LEGACY_SESSION_FILE = Path("data/ig_session.json")
_LEGACY_CRED_FILE    = Path("data/ig_credentials.json")
_DATA_DIR            = Path("data/ig")
# FloodWait 小于该秒数时等待后重试一次
_FLOOD_RETRY_MAX = 300
# 每个账号最多拉取的帖子数
_FETCH_LIMIT  = 20
# 视频列表缓存有效期（秒）
_MEDIA_CACHE_TTL = 1800



def _normalize_username(raw: str) -> str:
    raw = raw.strip()
    raw = re.sub(r"https?://(www\.)?instagram\.com/", "", raw)
    raw = raw.lstrip("@").rstrip("/")
    return raw.split("?")[0]


class IgPlugin(BasePlugin):
    name        = "ig"
    description = "#ig 从配置的 Instagram 账号随机发送视频"
    version     = "1.0.0"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._accounts: list[str] = []
        self._cl = None   # instagrapi Client
        # 缓存：username -> user_id（永久有效）
        self._uid_cache: dict[str, str] = {}
        # 缓存：username -> (timestamp, [video_pk, ...])
        self._media_cache: dict[str, tuple[float, list]] = {}
        self._following_cache: list[str] = []
        # 串行化对共享 instagrapi Client / 缓存的使用
        self._lock = asyncio.Lock()
        # 串行化登录（后台自动登录 与 #ig login）
        self._login_lock = asyncio.Lock()
        self._login_task: asyncio.Task | None = None
        # 文件路径：on_startup 前先用旧路径兜底
        self._config_file  = _LEGACY_CONFIG_FILE
        self._session_file = _LEGACY_SESSION_FILE
        self._cred_file    = _LEGACY_CRED_FILE

    async def on_startup(self):
        await self._init_paths()
        self._load_config()
        # 如果已保存凭据，在后台自动登录（可能卡在验证挑战上，不阻塞启动）
        cred = self._load_credentials()
        if cred and cred.get("username") and cred.get("password"):
            self._login_task = asyncio.create_task(
                self._background_login(cred["username"], cred["password"])
            )
        else:
            logger.info("[ig] 未配置登录信息，请发送 #ig login <用户名> <密码> 登录")
        logger.info("[ig] 插件就绪，已配置 %d 个账号", len(self._accounts))

    async def on_shutdown(self):
        if self._login_task and not self._login_task.done():
            self._login_task.cancel()

    async def _init_paths(self):
        """按 Telegram 账号 ID 隔离数据文件，避免多账号同时读写同一个 session。"""
        try:
            me = await self.client.get_me()
            acct_dir = _DATA_DIR / str(me.id)
        except Exception as e:
            logger.warning("[ig] 获取账号 ID 失败，继续使用共用文件: %s", e)
            return
        new_cfg  = acct_dir / "accounts.json"
        new_sess = acct_dir / "session.json"
        new_cred = acct_dir / "credentials.json"
        try:
            acct_dir.mkdir(parents=True, exist_ok=True)
            for old, new in ((_LEGACY_CONFIG_FILE, new_cfg),
                             (_LEGACY_SESSION_FILE, new_sess),
                             (_LEGACY_CRED_FILE, new_cred)):
                if not new.exists() and old.exists():
                    shutil.copyfile(old, new)
            for f in (new_sess, new_cred):
                if f.exists():
                    os.chmod(f, 0o600)
        except Exception as e:
            logger.warning("[ig] 迁移旧数据文件失败，继续使用共用文件: %s", e)
            return
        self._config_file, self._session_file, self._cred_file = new_cfg, new_sess, new_cred

    async def _background_login(self, username: str, password: str):
        try:
            async with self._login_lock:
                if self._cl:
                    return
                cl = await asyncio.get_running_loop().run_in_executor(
                    None, lambda: self._init_instagram(username, password)
                )
                if cl:
                    await self._set_client(cl)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning("[ig] 后台自动登录失败: %s", e)

    def _init_instagram(self, username: str, password: str):
        """初始化 instagrapi 客户端并登录（在线程池中执行），成功返回 Client，否则返回 None。"""
        try:
            from instagrapi import Client
            from instagrapi.mixins.challenge import ChallengeChoice, ChallengeUnknownStep
        except ImportError:
            logger.error("[ig] 未安装 instagrapi，请运行: pip install instagrapi")
            return None

        if not username or not password:
            logger.error("[ig] 用户名或密码为空")
            return None

        cl = Client()
        cl.delay_range = [1, 3]

        def _code_handler(user, choice):
            logger.info("[ig] 需要验证码，请查收邮箱/短信")
            return None
        cl.challenge_code_handler = _code_handler

        def _patched_resolve(challenge_url):
            step_name = cl.last_json.get("step_name", "")
            if step_name == "STEP_NAME":
                logger.info("[ig] 检测到 STEP_NAME 挑战，尝试选择邮箱验证...")
                cl._send_private_request(challenge_url, {"choice": "0"})
                code = cl.challenge_code_or_raised(ChallengeChoice.EMAIL, wait_seconds=5, attempts=24)
                if code:
                    cl._send_private_request(challenge_url, {"security_code": code})
                    if (cl.last_json.get("action", "") != "close"
                            or cl.last_json.get("status", "") != "ok"):
                        raise ChallengeUnknownStep(
                            "ChallengeResolve: 验证码提交失败 " + str(cl.last_json)[:200])
                    return True
            raise ChallengeUnknownStep(
                "ChallengeResolve: Unknown step_name " + step_name)
        cl.challenge_resolve_simple = _patched_resolve

        session_file = self._session_file
        if session_file.exists():
            try:
                cl.load_settings(session_file)
                cl.login(username, password)
                logger.info("[ig] 使用已有 session 登录成功")
            except Exception:
                logger.info("[ig] session 失效，重新登录...")
                cl = Client()
                cl.delay_range = [1, 3]
                cl.challenge_code_handler = _code_handler
                cl.challenge_resolve_simple = _patched_resolve
                cl.login(username, password)
        else:
            try:
                cl.login(username, password)
                logger.info("[ig] 登录成功")
            except ChallengeUnknownStep as e:
                logger.warning("[ig] 挑战失败: %s", e)
                raise Exception(
                    "Instagram 要求验证身份。\n"
                    "请先打开 Instagram App，确认登录通知，\n"
                    "或检查邮箱中的验证码，然后重试 #ig login。"
                )
            except Exception as e:
                logger.error("[ig] 登录失败: %s", e)
                raise

        session_file.parent.mkdir(parents=True, exist_ok=True)
        cl.dump_settings(session_file)
        try:
            os.chmod(session_file, 0o600)
        except Exception:
            pass
        return cl

    async def _set_client(self, cl):
        """在锁内替换 Client，并清空与旧账号相关的缓存。"""
        async with self._lock:
            self._cl = cl
            self._uid_cache.clear()
            self._media_cache.clear()
            self._following_cache = []

    async def setup(self):
        prefix = re.escape(self.config.get("CMD_PREFIX", "#"))
        cmd_re = re.compile(rf"^{prefix}ig(?:\s+(.*))?$", re.IGNORECASE)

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

            if action == "login":
                await self._cmd_login(event.chat_id, target)
            elif action == "logout":
                await self._cmd_logout(event.chat_id)
            elif action == "add":
                await self._cmd_add(event.chat_id, target)
            elif action == "del":
                await self._cmd_del(event.chat_id, target)
            elif action == "list":
                await self._cmd_list(event.chat_id)
            elif action == "following":
                await self._cmd_following(event.chat_id)
            else:
                await self._cmd_send(event.chat_id)

    # ── 子命令 ────────────────────────────────────────────────
    async def _cmd_login(self, chat_id: int, raw: str):
        parts = raw.split(maxsplit=1)
        if len(parts) < 2:
            await self._tip(
                chat_id,
                "用法：`#ig login <用户名> <密码>`\n"
                "示例：`#ig login myaccount MyPassword123`",
            )
            return

        username, password = parts[0].strip(), parts[1].strip()
        tip = await self.client.send_message(chat_id, f"登录 Instagram 中（{username}）...")
        try:
            # 等后台自动登录结束，再用新凭据登录
            async with self._login_lock:
                loop = asyncio.get_running_loop()
                new_cl = await loop.run_in_executor(
                    None, lambda: self._init_instagram(username, password)
                )
        except Exception as e:
            logger.error("[ig] 登录失败: %s", e)
            await tip.edit(f"登录失败：{e}")
            await asyncio.sleep(6)
            try:
                await tip.delete()
            except Exception:
                pass
            return

        if not new_cl:
            await tip.edit("登录失败，请检查用户名和密码")
            await asyncio.sleep(5)
            try:
                await tip.delete()
            except Exception:
                pass
            return

        await self._set_client(new_cl)
        # 保存凭据
        self._save_credentials(username, password)
        await tip.edit(f"Instagram 登录成功\n当前用户：`{username}`", parse_mode="md")
        await asyncio.sleep(4)
        try:
            await tip.delete()
        except Exception:
            pass

    async def _cmd_logout(self, chat_id: int):
        if self._login_task and not self._login_task.done():
            self._login_task.cancel()
        async with self._lock:
            self._cl = None
            self._uid_cache.clear()
            self._media_cache.clear()
            self._following_cache = []
        # 清除保存的文件（含旧版共用文件，避免下次启动又迁移回来）
        files = {self._cred_file, self._session_file, _LEGACY_CRED_FILE, _LEGACY_SESSION_FILE}
        for f in files:
            try:
                if f.exists():
                    f.unlink()
            except Exception:
                pass
        await self._tip(chat_id, "已退出 Instagram 并清除凭据")
    async def _cmd_add(self, chat_id: int, raw: str):
        if not raw:
            await self._tip(chat_id, "用法：`#ig add @username`")
            return

        raws = [s for s in re.split(r"[\s,，]+", raw) if s]
        ok_list, dup_list = [], []

        for r in raws:
            u = _normalize_username(r)
            if u in self._accounts:
                dup_list.append(u)
            else:
                self._accounts.append(u)
                ok_list.append(u)

        if ok_list:
            self._save_config()

        lines = []
        if ok_list:
            lines.append("已添加：" + "、".join(f"`{u}`" for u in ok_list))
        if dup_list:
            lines.append("已存在，跳过：" + "、".join(f"`{u}`" for u in dup_list))
        lines.append(f"\n当前共 {len(self._accounts)} 个账号")
        await self._tip(chat_id, "\n".join(lines))

    async def _cmd_del(self, chat_id: int, raw: str):
        if not raw:
            await self._tip(chat_id, "用法：`#ig del @username`")
            return

        raws = [s for s in re.split(r"[\s,，]+", raw) if s]
        ok_list, miss_list = [], []

        for r in raws:
            u = _normalize_username(r)
            if u in self._accounts:
                self._accounts.remove(u)
                ok_list.append(u)
            else:
                miss_list.append(u)

        if ok_list:
            self._save_config()

        lines = []
        if ok_list:
            lines.append("已移除：" + "、".join(f"`{u}`" for u in ok_list))
        if miss_list:
            lines.append("不在列表，跳过：" + "、".join(f"`{u}`" for u in miss_list))
        lines.append(f"\n当前共 {len(self._accounts)} 个账号")
        await self._tip(chat_id, "\n".join(lines))

    async def _cmd_list(self, chat_id: int):
        if not self._accounts:
            await self._tip(chat_id, "尚未配置账号\n使用 `#ig add @用户名` 添加")
            return

        lines = ["**Instagram 账号**", ""]
        for i, u in enumerate(self._accounts, 1):
            lines.append(f"  {i}. `{u}`")
        lines.append(f"\n共 {len(self._accounts)} 个账号")
        await self._tip(chat_id, "\n".join(lines), delay=8)

    async def _cmd_send(self, chat_id: int):
        if not self._cl:
            if self._login_task and not self._login_task.done():
                await self._tip(chat_id, "Instagram 正在后台登录中，请稍后再试")
                return
            await self._tip(
                chat_id,
                "Instagram 未登录\n请先使用：`#ig login <用户名> <密码>`",
            )
            return

        if self._lock.locked():
            await self._tip(chat_id, "上一个 #ig 任务尚未完成，请稍候")
            return

        async with self._lock:
            await self._send_locked(chat_id)

    async def _send_locked(self, chat_id: int):
        if not self._cl:
            await self._tip(chat_id, "Instagram 未登录")
            return
        # 局部账号池：手动配置的账号优先，否则用关注列表（绝不修改 self._accounts）
        pool = list(self._accounts)
        if not pool:
            pool = await self._get_following()
            if not pool:
                await self._tip(chat_id, "没有可用的关注账号")
                return

        tip = await self.client.send_message(chat_id, "随机抽取 Instagram 视频中...")

        video_path = None
        try:
            loop = asyncio.get_running_loop()
            for username in random.sample(pool, min(3, len(pool))):
                try:
                    media_path = await loop.run_in_executor(
                        None, self._fetch_random_video, username
                    )
                    if media_path:
                        video_path = media_path
                        break
                except Exception as e:
                    logger.warning("[ig] 获取 %s 视频失败: %s", username, e)
                    continue

            if not video_path:
                await self._safe_edit(tip, "未找到可用视频，请检查账号配置")
                await asyncio.sleep(4)
                await self._safe_delete(tip)
                return

            await self._safe_edit(tip, "发送中...")
            try:
                await self._send_video(chat_id, video_path)
            except Exception as e:
                logger.warning("[ig] 发送视频失败: %s", e)
                await self._safe_edit(tip, f"发送失败：{e}")
                await asyncio.sleep(5)
            await self._safe_delete(tip)
        except Exception as e:
            logger.exception("[ig] #ig 执行出错: %s", e)
            await self._safe_edit(tip, f"出错：{e}")
            await asyncio.sleep(5)
            await self._safe_delete(tip)
        finally:
            if video_path and Path(video_path).exists():
                try:
                    Path(video_path).unlink()
                except Exception:
                    pass

    async def _send_video(self, chat_id: int, video_path: str):
        for attempt in range(2):
            try:
                await self.client.send_file(chat_id, file=video_path, spoiler=True)
                return
            except FloodWaitError as e:
                if attempt == 0 and e.seconds < _FLOOD_RETRY_MAX:
                    logger.info("[ig] FloodWait %ds，等待后重试", e.seconds)
                    await asyncio.sleep(e.seconds + 1)
                    continue
                raise

    # ── 核心抓取 ──────────────────────────────────────────────

    def _fetch_random_video(self, username: str) -> str | None:
        """
        从指定 Instagram 账号随机取一条视频并下载到临时目录，
        返回本地文件路径。
        user_id 永久缓存；视频列表缓存 _MEDIA_CACHE_TTL 秒。
        """
        # 1. 获取 user_id（缓存）
        if username not in self._uid_cache:
            self._uid_cache[username] = self._cl.user_id_from_username(username)
        user_id = self._uid_cache[username]

        # 2. 获取视频 pk 列表（带 TTL 缓存）
        now = time.monotonic()
        cache_entry = self._media_cache.get(username)
        if cache_entry and now - cache_entry[0] < _MEDIA_CACHE_TTL:
            video_pks = cache_entry[1]
            logger.debug("[ig] 使用缓存视频列表 %s (%d 条)", username, len(video_pks))
        else:
            medias = self._cl.user_medias(user_id, amount=_FETCH_LIMIT)
            video_pks = [m.pk for m in medias if m.media_type == 2]
            self._media_cache[username] = (now, video_pks)
            logger.debug("[ig] 已刷新视频列表 %s (%d 条)", username, len(video_pks))

        if not video_pks:
            return None

        # 3. 随机选一条并下载
        chosen_pk = random.choice(video_pks)
        tmp_dir = Path(tempfile.gettempdir())
        path = self._cl.video_download(chosen_pk, folder=tmp_dir)
        return str(path)

    # ── 工具方法 ──────────────────────────────────────────────


    async def _cmd_following(self, chat_id: int):
        """显示当前登录账号的关注列表。"""
        if not self._cl:
            await self._tip(chat_id, "Instagram 未登录")
            return
        async with self._lock:
            users = await self._get_following()
        if not users:
            await self._tip(chat_id, "没有关注任何账号")
            return
        lines = [f"<b>关注列表</b>  共 {len(users)} 个账号"]
        for i, u in enumerate(users[:30], 1):
            lines.append(f"  {i}. {html.escape(u)}")
        if len(users) > 30:
            lines.append(f"  ...还有 {len(users)-30} 个")
        await self._tip(chat_id, "\n".join(lines), delay=15, parse_mode="html")

    async def _get_following(self) -> list[str]:
        """从 Instagram 获取当前登录账号的关注列表（缓存）。调用方需持有 self._lock。"""
        if self._following_cache:
            return list(self._following_cache)
        cl = self._cl
        if not cl:
            return []
        try:
            loop = asyncio.get_running_loop()
            user_id = cl.user_id
            following = await loop.run_in_executor(
                None, lambda: cl.user_following(user_id, amount=0, use_cache=False)
            )
            self._following_cache = [u.username for u in following.values()]
            logger.info("[ig] 已获取关注列表: %d 个账号", len(self._following_cache))
        except Exception as e:
            logger.warning("[ig] 获取关注列表失败: %s", e)
            return []
        return list(self._following_cache)

    async def _tip(self, chat_id: int, text: str, delay: int = 5, parse_mode=None):
        kwargs = {"parse_mode": parse_mode} if parse_mode else {}
        try:
            msg = await self.client.send_message(chat_id, text, **kwargs)
        except Exception as e:
            logger.warning("[ig] 发送提示失败: %s", e)
            return
        await asyncio.sleep(delay)
        await self._safe_delete(msg)

    @staticmethod
    async def _safe_edit(msg, text: str):
        try:
            await msg.edit(text)
        except Exception as e:
            logger.debug("[ig] 编辑提示失败: %s", e)

    @staticmethod
    async def _safe_delete(msg):
        try:
            await msg.delete()
        except Exception:
            pass

    # ── 配置持久化 ────────────────────────────────────────────

    def _save_credentials(self, username: str, password: str):
        try:
            f = self._cred_file
            f.parent.mkdir(parents=True, exist_ok=True)
            data = json.dumps({"username": username, "password": password}, ensure_ascii=False)
            # 以 0600 权限创建，避免明文密码被其他用户读取
            fd = os.open(f, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fp:
                fp.write(data)
            os.chmod(f, 0o600)
        except Exception as e:
            logger.warning("[ig] 保存凭据失败: %s", e)

    def _load_credentials(self) -> dict | None:
        try:
            if self._cred_file.exists():
                return json.loads(self._cred_file.read_text())
        except Exception as e:
            logger.warning("[ig] 加载凭据失败: %s", e)
        return None

    def _save_config(self):
        try:
            self._config_file.parent.mkdir(parents=True, exist_ok=True)
            self._config_file.write_text(
                json.dumps({"accounts": self._accounts}, ensure_ascii=False, indent=2)
            )
        except Exception as e:
            logger.warning("[ig] 保存配置失败: %s", e)

    def _load_config(self):
        try:
            if self._config_file.exists():
                data = json.loads(self._config_file.read_text())
                self._accounts = list(data.get("accounts", []))
        except Exception as e:
            logger.warning("[ig] 加载配置失败: %s", e)
