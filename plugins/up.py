"""
插件: up —— 从 GitHub 拉取最新代码并重启

用法:
  #up          —— git pull + 重启
  #up status   —— 仅查看远程是否有更新（不拉取）
  #up --force  —— git fetch + reset --hard 到远程（丢弃本地修改）
"""
import asyncio
import json
import logging
import os
import re
import sys
from pathlib import Path

from telethon import events

from core import sysenv
from core.plugin_base import BasePlugin

logger = logging.getLogger(__name__)

_BOT_DIR  = Path(__file__).resolve().parent.parent
_DATA_DIR = _BOT_DIR / "data"
# 旧版（不分账号）的待删除记录，兼容处理一次
_LEGACY_PENDING_FILE = _DATA_DIR / ".up_pending_delete"

_GIT_TIMEOUT = 60
_PIP_TIMEOUT = 600

_AUTH_MARKERS = (
    "could not read Username",
    "Authentication failed",
    "Repository not found",
    "Permission denied (publickey)",
)
_AUTH_HINT = "仓库为私有或凭据缺失，请把仓库设为公开或配置 SSH key / token"


async def _exec(argv: list[str], timeout: float, env: dict | None = None) -> tuple[str, int]:
    """异步执行命令（不阻塞事件循环），返回 (合并输出, exit_code)；超时/找不到命令返回 (说明, -1)"""
    full_env = os.environ.copy()
    if env:
        full_env.update(env)
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=str(_BOT_DIR),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=full_env,
        )
    except FileNotFoundError:
        return f"命令不存在: {argv[0]}", -1
    try:
        out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        await proc.wait()
        return f"命令超时({timeout:g}s): {' '.join(argv)}", -1
    out = out_b.decode("utf-8", "replace").strip()
    err = err_b.decode("utf-8", "replace").strip()
    combined = out + ("\n" + err if err else "")
    return combined, proc.returncode


async def _git(*args: str, timeout: float = _GIT_TIMEOUT) -> tuple[str, int]:
    """在 bot 根目录执行 git 命令，返回 (output, exit_code)；禁止交互式输入凭据"""
    env = {"GIT_TERMINAL_PROMPT": "0"}
    if not os.getenv("GIT_SSH_COMMAND"):
        env["GIT_SSH_COMMAND"] = "ssh -o BatchMode=yes"
    return await _exec(["git", *args], timeout, env)


def _err_text(out: str, limit: int = 500) -> str:
    """失败输出 → 展示文本；凭据/私有仓库类错误给出明确提示"""
    if any(m in out for m in _AUTH_MARKERS):
        return f"{_AUTH_HINT}\n`{out[:300]}`"
    return f"`{out[:limit]}`"


async def _upstream() -> str:
    """当前分支的上游（@{u}），没配置上游时回退 origin/<当前分支>"""
    out, code = await _git("rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}")
    if code == 0 and out.strip() and "\n" not in out.strip():
        return out.strip()
    out, code = await _git("rev-parse", "--abbrev-ref", "HEAD")
    branch = out.strip() if code == 0 else ""
    if not branch or branch == "HEAD" or "\n" in branch:
        branch = "main"
    return f"origin/{branch}"


class UpPlugin(BasePlugin):
    name        = "up"
    description = "#up 从 GitHub 拉取最新代码并重启 Bot"
    version     = "1.1.0"

    async def _pending_file(self) -> Path:
        """每个账号一个待删除记录文件（绝对路径）"""
        try:
            me = await self.client.get_me(input_peer=True)
            acc = getattr(me, "user_id", None)
        except Exception:
            acc = None
        return _DATA_DIR / (f".up_pending_delete.{acc}" if acc else ".up_pending_delete")

    async def on_startup(self):
        """重启后清理上一次的提示消息"""
        pending = await self._pending_file()
        for f in dict.fromkeys([pending, _LEGACY_PENDING_FILE]):
            if not f.exists():
                continue
            try:
                data = json.loads(f.read_text())
                f.unlink(missing_ok=True)
                await self.client.delete_messages(data["chat_id"], [data["msg_id"]])
                logger.info("[up] 已删除上一次重启提示消息")
            except Exception as e:
                logger.warning("[up] 清理重启提示消息失败: %s", e)
            finally:
                f.unlink(missing_ok=True)

    async def setup(self):
        prefix = re.escape(self.config.get("CMD_PREFIX", "#"))
        actual_prefix = self.config.get("CMD_PREFIX", "#")

        @self.client.on(events.NewMessage(
            outgoing=True,
            pattern=rf"(?i)^{prefix}up(\s+.*)?$",
        ))
        async def cmd_handler(event):
            raw_text = event.raw_text.strip()
            args = raw_text[len(actual_prefix + "up"):].strip().lower()

            await event.delete()

            msg = await event.client.send_message(
                event.chat_id, "检查远程仓库...", parse_mode="md",
            )

            async def _fail(text: str, delay: float = 8):
                await msg.edit(text)
                await asyncio.sleep(delay)
                try:
                    await msg.delete()
                except Exception:
                    pass

            upstream = await _upstream()

            # ── #up status —— 仅检查远程更新 ────────────────
            if args == "status":
                out, code = await _git("remote", "update")
                if code != 0:
                    await _fail(f"更新检查失败\n{_err_text(out)}")
                    return

                out, code = await _git("log", f"HEAD..{upstream}", "--oneline", "--no-decorate")
                if code != 0:
                    await _fail(f"更新检查失败\n{_err_text(out)}")
                elif not out.strip():
                    await msg.edit("已是最新版本")
                    await asyncio.sleep(4)
                    await msg.delete()
                else:
                    lines = out.strip().split("\n")
                    await msg.edit(f"远程有 {len(lines)} 个新提交\n`{out[:1500]}`")
                    await asyncio.sleep(15)
                    await msg.delete()
                return

            # ── #up  —— 拉取并重启 ────────────
            force = "--force" in args

            await msg.edit("获取远程更新...")

            out_fetch, code_fetch = await _git("fetch")
            if code_fetch != 0:
                await _fail(f"获取远程更新失败\n{_err_text(out_fetch)}")
                return

            # 先看有没有新提交（这份列表就是更新内容）
            out_log, code_log = await _git("log", f"HEAD..{upstream}", "--oneline", "--no-decorate")
            if code_log != 0:
                await _fail(f"获取远程更新失败\n{_err_text(out_log)}")
                return
            if not out_log.strip():
                await msg.edit("已是最新版本，无需更新")
                await asyncio.sleep(4)
                await msg.delete()
                return

            await msg.edit("拉取最新代码...")

            old_head, _ = await _git("rev-parse", "HEAD")
            old_head = old_head.strip()

            out_status, _ = await _git("status", "--porcelain")
            has_local_changes = bool(out_status.strip())
            stash_note = ""

            if force:
                out, code = await _git("reset", "--hard", upstream)
                if code == 0:
                    await _git("clean", "-fd")
            elif has_local_changes:
                out_s, code_s = await _git("stash", "push", "-u", "-m", "tgub-up-autostash")
                if code_s != 0:
                    await _fail(f"暂存本地修改失败\n`{out_s[:800]}`", 10)
                    return
                out, code = await _git("merge", "--ff-only", upstream)
                out_p, code_p = await _git("stash", "pop")
                if code_p != 0:
                    # 恢复冲突：工作区还原为干净状态，本地修改仍保留在 stash 中
                    await _git("reset", "--hard", "HEAD")
                    stash_note = (
                        "本地修改恢复时冲突，已保留在 stash 中（git stash list 查看），"
                        f"请手动处理\n`{out_p[:500]}`"
                    )
            else:
                out, code = await _git("merge", "--ff-only", upstream)

            if code != 0:
                text = f"拉取失败\n{_err_text(out, 1000)}"
                if stash_note:
                    text += "\n" + stash_note
                await _fail(text, 10)
                return

            commits = out_log.strip()

            if stash_note:
                # 代码已更新，但本地修改未能恢复：不自动重启，交给用户处理
                await msg.edit(
                    f"更新完成\n```\n{commits[:1200]}\n```\n{stash_note}\n已取消自动重启"
                )
                return

            # requirements.txt 有变化 → 先装依赖
            new_head, _ = await _git("rev-parse", "HEAD")
            changed, code_d = await _git("diff", "--name-only", old_head, new_head.strip())
            if code_d == 0 and "requirements.txt" in changed.split("\n"):
                await msg.edit("依赖有变化，正在安装 requirements.txt ...")
                out_pip, code_pip = await _exec(
                    [sys.executable, "-m", "pip", "install", "-r", "requirements.txt"],
                    _PIP_TIMEOUT,
                )
                if code_pip != 0:
                    logger.error("[up] 依赖安装失败: %s", out_pip[-2000:])
                    await msg.edit(
                        f"代码已更新，但依赖安装失败，已取消重启\n`{out_pip[-800:]}`"
                    )
                    return

            # 写入待删除记录，重启后清理
            pending = await self._pending_file()
            pending.parent.mkdir(parents=True, exist_ok=True)
            pending.write_text(json.dumps({
                "chat_id": event.chat_id,
                "msg_id": msg.id,
            }))

            await msg.edit(
                f"更新完成\n```\n{commits[:1500]}\n```\n重启中..."
            )

            await asyncio.sleep(2)
            logger.info("[up] 代码更新完成，触发重启")
            # 与 #reboot 共用重启逻辑（systemd / OpenRC / screen）；成功时通常不会返回
            ok, detail = await sysenv.restart_self()
            if not ok:
                logger.error("[up] 重启失败: %s", detail)
                pending.unlink(missing_ok=True)
                await msg.edit(
                    f"更新完成\n```\n{commits[:1200]}\n```\n自动重启失败：{detail[:400]}\n请手动重启"
                )
