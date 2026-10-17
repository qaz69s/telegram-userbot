"""
插件: speedtest —— 测试网络速度（Ookla 官方 CLI）

安装官方 CLI（跨发行版，插件会自动完成，无需手动操作）：
  · 非 Debian 系（Alpine 等）：下载 Ookla 官方静态二进制（musl/glibc 通用）
  · Debian/Ubuntu：退回官方 apt 源安装
  手动安装：https://www.speedtest.net/apps/cli

用法:
  #speedtest           —— 自动选最佳服务器测速
  #speedtest l         —— 列出附近可用服务器（含 ID）
  #speedtest <ID>      —— 指定服务器 ID 测速
"""

import asyncio
import json
import logging
import os
import platform
import re
import shutil
import subprocess
import tarfile
import tempfile
import urllib.request
from functools import partial
from pathlib import Path

from telethon import events

from core import sysenv
from core.plugin_base import BasePlugin

logger = logging.getLogger(__name__)

_BIN = "speedtest"  # Ookla 官方 CLI 二进制名称
# 首次运行需接受许可，加上这两个参数静默同意
_BASE_FLAGS = ["--accept-license", "--accept-gdpr", "--format=json"]


def _is_official_cli() -> bool:
    """判断当前 speedtest 是否为 Ookla 官方 CLI（而非 sivel Python 版）"""
    if shutil.which(_BIN) is None:
        return False
    try:
        r = subprocess.run(
            [_BIN, "--version"], capture_output=True, text=True, timeout=10,
        )
        out = (r.stdout or "") + (r.stderr or "")
        # 官方 CLI 版本输出形如 "Speedtest by Ookla ..."，sivel 版输出 "speedtest-cli x.y.z"
        return "Ookla" in out
    except Exception:
        return False


def _check_binary() -> bool:
    """检查是否安装了 Ookla 官方 CLI（sivel Python 版视为不可用）"""
    return _is_official_cli()


def _arch() -> str:
    """Ookla 静态包支持的架构标识（不支持时返回空串）"""
    machine = platform.machine().lower()
    return {
        "x86_64": "x86_64", "amd64": "x86_64",
        "aarch64": "aarch64", "arm64": "aarch64",
    }.get(machine, "")


def _install_target_dir() -> Path:
    """确定安装目录：root/sudo → /usr/local/bin；普通用户 → ~/.local/bin"""
    if sysenv.is_root() or sysenv.sudo_prefix():
        return Path("/usr/local/bin")
    target = Path.home() / ".local" / "bin"
    target.mkdir(parents=True, exist_ok=True)
    return target


def _install_static_binary():
    """下载 Ookla 官方静态二进制（Alpine/musl 与 glibc 通用）"""
    arch = _arch()
    if not arch:
        raise RuntimeError(f"不支持的 CPU 架构: {platform.machine()}")

    version = os.getenv("OOKLA_SPEEDTEST_VERSION", "1.2.0")
    url = f"https://install.speedtest.net/app/cli/ookla-speedtest-{version}-linux-{arch}.tgz"

    tmpdir = Path(tempfile.mkdtemp(prefix="ookla_"))
    tgz = tmpdir / "speedtest.tgz"
    logger.info("[speedtest] 下载官方静态二进制: %s", url)
    urllib.request.urlretrieve(url, tgz)

    with tarfile.open(tgz, "r:gz") as tar:
        tar.extractall(tmpdir)

    src = tmpdir / "speedtest"
    if not src.exists():
        raise RuntimeError("压缩包内未找到 speedtest 二进制")

    dest_dir = _install_target_dir()
    dest = dest_dir / "speedtest"
    try:
        shutil.copy2(src, dest)
    except PermissionError:
        # /usr/local/bin 需要 root，改用用户目录
        dest_dir = Path.home() / ".local" / "bin"
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / "speedtest"
        shutil.copy2(src, dest)

    dest.chmod(0o755)
    shutil.rmtree(tmpdir, ignore_errors=True)

    # 用户目录安装时补 PATH，保证 shutil.which 能找到
    if str(dest_dir) not in os.environ.get("PATH", "").split(":"):
        os.environ["PATH"] = f"{dest_dir}:{os.environ.get('PATH', '')}"
        logger.info("[speedtest] 已将 %s 加入当前进程 PATH", dest_dir)

    logger.info("[speedtest] 已安装: %s", dest)


def _install_via_apt_repo():
    """Debian/Ubuntu：官方 apt 源安装（静态包不可用时的兜底）"""
    if not shutil.which("apt-get"):
        raise RuntimeError("当前系统没有 apt-get")

    script_path = "/tmp/_ookla_speedtest_setup.sh"
    urllib.request.urlretrieve(
        "https://packagecloud.io/install/repositories/ookla/speedtest-cli/script.deb.sh",
        script_path,
    )
    os.chmod(script_path, 0o755)

    subprocess.run(["bash", script_path], check=True, capture_output=True)
    subprocess.run(["apt-get", "install", "-y", "speedtest"], check=True, capture_output=True)


def _do_install_binary():
    """在线程池中运行：自动安装 Ookla speedtest CLI（跨发行版）"""
    # 先移除不兼容的 sivel speedtest-cli（Python 版），避免参数冲突
    for rm_cmd in (
        ["apt-get", "remove", "-y", "speedtest-cli"],
        ["apk", "del", "speedtest-cli"],
        ["pip3", "uninstall", "-y", "speedtest-cli"],
    ):
        try:
            subprocess.run(rm_cmd, capture_output=True, timeout=60)
        except Exception:
            pass

    errors = []
    # 静态二进制：glibc / musl 全兼容，优先使用
    try:
        _install_static_binary()
        return
    except Exception as e:                      # noqa: BLE001
        errors.append(f"静态二进制安装失败: {e}")
        logger.warning("[speedtest] 静态二进制安装失败: %s", e)

    # 兜底：Debian/Ubuntu 走官方 apt 源
    if shutil.which("apt-get"):
        try:
            _install_via_apt_repo()
            return
        except Exception as e:                  # noqa: BLE001
            errors.append(f"apt 源安装失败: {e}")

    raise RuntimeError("；".join(errors))


def _fmt_speed(bytes_per_sec: float) -> str:
    """bytes/s → 人类可读（Mbps / Gbps）"""
    mbps = bytes_per_sec * 8 / 1_000_000
    if mbps >= 1000:
        return f"{mbps / 1000:.2f} Gbps"
    return f"{mbps:.2f} Mbps"


def _fmt_ping(ms: float) -> str:
    return f"{ms:.2f} ms"


# ── 同步工作函数（在 executor 中运行）────────────────────────────

def _do_list_servers() -> list[dict]:
    """获取附近服务器列表（同步）"""
    result = subprocess.run(
        [_BIN, "-L"] + _BASE_FLAGS,
        capture_output=True, text=True, timeout=30,
    )
    raw = result.stdout.strip()

    if raw:
        json_start = raw.find("{")
        if json_start > 0:
            raw = raw[json_start:]

    if not raw:
        raise RuntimeError(result.stderr.strip() or "speedtest 命令未返回数据")

    try:
        data = json.loads(raw)
    except json.JSONDecodeError as e:
        logger.error("[speedtest] 服务器列表 JSON 解析失败，原始输出: %r", result.stdout)
        raise RuntimeError(f"输出解析失败（{e}）") from e
    # 官方 CLI 返回格式：{"servers": [...]} 或直接为数组
    servers = data if isinstance(data, list) else data.get("servers", [])
    out = []
    for srv in servers[:15]:
        out.append({
            "id":       srv.get("id", ""),
            "name":     srv.get("name", ""),
            "location": srv.get("location", ""),
            "country":  srv.get("country", ""),
            "host":     srv.get("host", ""),
        })
    return out


def _do_speedtest(server_id: int | None) -> dict:
    """执行测速（同步），返回解析后的结果字典"""
    cmd = [_BIN] + _BASE_FLAGS
    if server_id:
        cmd += ["-s", str(server_id)]

    result = subprocess.run(
        cmd, capture_output=True, text=True, timeout=120,
    )
    raw = result.stdout.strip()

    # Ookla CLI 有时会在 JSON 前输出 License 提示行，需提取纯 JSON 部分
    if raw:
        # 找到第一个 '{' 开始的位置
        json_start = raw.find("{")
        if json_start > 0:
            raw = raw[json_start:]

    if not raw:
        stderr = result.stderr.strip()
        logger.error("[speedtest] 命令输出为空，stderr: %s", stderr)
        raise RuntimeError(stderr or "speedtest 未返回任何数据")

    try:
        data = json.loads(raw)
    except json.JSONDecodeError as e:
        logger.error("[speedtest] JSON 解析失败，原始输出: %r，stderr: %r", result.stdout, result.stderr)
        raise RuntimeError(f"输出解析失败（{e}），请检查 speedtest 版本是否支持 --format=json") from e

    # 官方 CLI 用 type=log 行报告错误
    if data.get("type") == "log" or "error" in data:
        err_msg = data.get("message") or data.get("error", "未知错误")
        raise RuntimeError(f"speedtest 报错：{err_msg}")

    ping_info = data.get("ping", {})
    dl = data.get("download", {}).get("bandwidth", 0)   # bytes/s
    ul = data.get("upload", {}).get("bandwidth", 0)     # bytes/s
    srv = data.get("server", {})

    return {
        "download":   dl,
        "upload":     ul,
        "ping":       ping_info.get("latency", 0),
        "jitter":     ping_info.get("jitter", 0),
        "isp":        data.get("isp", ""),
        "result_url": data.get("result", {}).get("url", ""),
        "server": {
            "id":       srv.get("id", ""),
            "name":     srv.get("name", ""),
            "location": srv.get("location", ""),
            "country":  srv.get("country", ""),
            "host":     srv.get("host", ""),
        },
    }


class SpeedtestPlugin(BasePlugin):
    name        = "speedtest"
    description = "#speedtest 使用 Ookla 官方 CLI 测试网络速度"
    version     = "2.0.0"

    async def on_startup(self):
        if _is_official_cli():
            logger.info("[speedtest] 插件就绪（Ookla 官方 CLI）")
        elif shutil.which(_BIN):
            logger.warning(
                "[speedtest] 检测到不兼容的 speedtest-cli（sivel Python 版），"
                "首次使用 #speedtest 时将自动替换为 Ookla 官方 CLI"
            )
        else:
            logger.warning("[speedtest] 未找到 speedtest CLI，首次使用 #speedtest 时将自动安装")

    async def _ensure_binary(self, chat_id: int, tip_msg) -> bool:
        """检查是否为 Ookla 官方 CLI，不是则自动替换安装。返回 True 表示可用。"""
        if _check_binary():
            return True

        if not _arch():
            await tip_msg.edit(
                f"当前架构 {platform.machine()} 无官方静态包\n"
                "请手动安装: https://www.speedtest.net/apps/cli"
            )
            return False

        await tip_msg.edit("正在安装/替换为 Ookla 官方 speedtest CLI...")
        try:
            loop = asyncio.get_running_loop()
            await loop.run_in_executor(None, _do_install_binary)
        except Exception as e:
            logger.error("[speedtest] 自动安装失败: %s", e)
            await tip_msg.edit(
                f"自动安装失败：{e}\n"
                "请手动安装: https://www.speedtest.net/apps/cli"
            )
            return False

        if not _check_binary():
            await tip_msg.edit("安装后仍未找到 `speedtest`，请手动检查")
            return False

        logger.info("[speedtest] Ookla speedtest CLI 自动安装完成")
        return True

    async def setup(self):
        prefix = re.escape(self.config.get("CMD_PREFIX", "#"))
        cmd_re = re.compile(rf"^{prefix}speedtest(?:\s+(.*))?$", re.IGNORECASE)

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

            raw_args = (m.group(1) or "").strip().lower()
            parts = raw_args.split()

            if not parts:
                await self._cmd_run(event.chat_id, server_id=None)

            elif parts[0] == "l":
                await self._cmd_list(event.chat_id)

            elif parts[0].isdigit():
                await self._cmd_run(event.chat_id, server_id=int(parts[0]))

            else:
                await self._tip(
                    event.chat_id,
                    "用法：\n"
                    "`#speedtest` — 自动选服务器测速\n"
                    "`#speedtest l` — 列出附近可用服务器\n"
                    "`#speedtest <ID>` — 指定服务器 ID 测速",
                    delay=8,
                )

    # ── 子命令 ────────────────────────────────────────────────

    async def _cmd_list(self, chat_id: int):
        tip = await self.client.send_message(chat_id, "获取服务器列表中...")
        if not await self._ensure_binary(chat_id, tip):
            return
        try:
            loop = asyncio.get_running_loop()
            servers = await loop.run_in_executor(None, _do_list_servers)
        except Exception as e:
            logger.error("[speedtest] 获取服务器列表失败: %s", e)
            await tip.edit(f"获取失败：{e}")
            await asyncio.sleep(5)
            try:
                await tip.delete()
            except Exception:
                pass
            return

        if not servers:
            await tip.edit("未获取到服务器列表")
            return

        lines = ["**附近可用服务器（最近 15 个）**\n"]
        for srv in servers:
            lines.append(
                f"• `{srv['id']}` **{srv['name']}** — {srv['location']}, {srv['country']}"
            )
        lines.append("\n使用 `#speedtest <ID>` 指定服务器测速")
        await tip.edit("\n".join(lines))

    async def _cmd_run(self, chat_id: int, server_id: int | None):
        srv_str = f"服务器 `{server_id}`" if server_id else "自动选择服务器"
        tip = await self.client.send_message(chat_id, f"测速中（{srv_str}）...")
        if not await self._ensure_binary(chat_id, tip):
            return

        try:
            loop = asyncio.get_running_loop()
            res = await loop.run_in_executor(None, partial(_do_speedtest, server_id))
        except Exception as e:
            logger.error("[speedtest] 测速失败: %s", e)
            await tip.edit(f"测速失败：{e}")
            await asyncio.sleep(5)
            try:
                await tip.delete()
            except Exception:
                pass
            return

        srv = res["server"]
        jitter_line = f"\n抖动    `{_fmt_ping(res['jitter'])}`" if res["jitter"] else ""
        isp_line    = f"\nISP     {res['isp']}" if res["isp"] else ""

        caption = (
            f"**测速结果**\n\n"
            f"服务器  `{srv['id']}` {srv['name']}\n"
            f"节点    {srv['location']}, {srv['country']}"
            f"{isp_line}\n\n"
            f"下载    `{_fmt_speed(res['download'])}`\n"
            f"上传    `{_fmt_speed(res['upload'])}`\n"
            f"延迟    `{_fmt_ping(res['ping'])}`"
            f"{jitter_line}"
        )

        # 直接把 .png URL 传给 Telethon，由 Telegram 服务端下载图片
        await tip.delete()
        if res["result_url"]:
            try:
                await self.client.send_file(
                    chat_id,
                    file=f'{res["result_url"]}.png',
                    caption=caption,
                    force_document=False,
                )
                return
            except Exception as e:
                logger.warning("[speedtest] 发送结果图失败，退回文字: %s", e)

        await self.client.send_message(chat_id, caption)

    async def _tip(self, chat_id: int, text: str, delay: int = 5):
        msg = await self.client.send_message(chat_id, text)
        await asyncio.sleep(delay)
        try:
            await msg.delete()
        except Exception:
            pass
