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
import sys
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


_DOWNLOAD_TIMEOUT = 30


def _download(url: str, dest: Path | str, timeout: int = _DOWNLOAD_TIMEOUT) -> None:
    """带超时地下载文件（urlretrieve 没有超时参数，可能永久挂起）"""
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp, open(dest, "wb") as fp:
        shutil.copyfileobj(resp, fp)


def _safe_extract(tar: tarfile.TarFile, dest: Path) -> None:
    """安全解压：3.11.4+ 使用 filter="data"，否则手动校验成员防止路径穿越"""
    if hasattr(tarfile, "data_filter"):
        tar.extractall(dest, filter="data")
        return
    base = dest.resolve()
    members = []
    for member in tar.getmembers():
        if member.issym() or member.islnk() or member.isdev():
            continue
        if not (member.isfile() or member.isdir()):
            continue
        target = (base / member.name).resolve()
        if target != base and base not in target.parents:
            raise RuntimeError(f"压缩包含非法路径: {member.name}")
        member.mode &= 0o755
        members.append(member)
    tar.extractall(dest, members=members)


def _install_static_binary():
    """下载 Ookla 官方静态二进制（Alpine/musl 与 glibc 通用）"""
    arch = _arch()
    if not arch:
        raise RuntimeError(f"不支持的 CPU 架构: {platform.machine()}")

    version = os.getenv("OOKLA_SPEEDTEST_VERSION", "1.2.0")
    url = f"https://install.speedtest.net/app/cli/ookla-speedtest-{version}-linux-{arch}.tgz"

    tmpdir = Path(tempfile.mkdtemp(prefix="ookla_"))
    try:
        tgz = tmpdir / "speedtest.tgz"
        logger.info("[speedtest] 下载官方静态二进制: %s", url)
        _download(url, tgz)

        extract_dir = tmpdir / "x"
        extract_dir.mkdir()
        with tarfile.open(tgz, "r:gz") as tar:
            _safe_extract(tar, extract_dir)

        src = extract_dir / "speedtest"
        if not src.is_file():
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
    finally:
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

    fd, script_path = tempfile.mkstemp(prefix="ookla_setup_", suffix=".sh")
    os.close(fd)
    try:
        _download(
            "https://packagecloud.io/install/repositories/ookla/speedtest-cli/script.deb.sh",
            script_path,
        )
        os.chmod(script_path, 0o700)
        sudo = sysenv.sudo_prefix()
        env = dict(os.environ, DEBIAN_FRONTEND="noninteractive")
        subprocess.run(
            sudo + ["bash", script_path],
            check=True, capture_output=True, timeout=300, env=env,
        )
        subprocess.run(
            sudo + ["apt-get", "install", "-y", "speedtest"],
            check=True, capture_output=True, timeout=300, env=env,
        )
    finally:
        try:
            os.unlink(script_path)
        except OSError:
            pass


def _remove_sivel_cli():
    """仅当检测到 sivel speedtest-cli（Python 版）时才卸载它，避免误删系统包"""
    if not shutil.which(_BIN) or _is_official_cli():
        return

    # pip 安装的 sivel 版：用当前解释器对应的 pip 卸载
    try:
        r = subprocess.run(
            [sys.executable, "-m", "pip", "show", "speedtest-cli"],
            capture_output=True, text=True, timeout=60,
        )
        if r.returncode == 0:
            subprocess.run(
                [sys.executable, "-m", "pip", "uninstall", "-y", "speedtest-cli"],
                capture_output=True, timeout=120,
            )
    except Exception:                           # noqa: BLE001
        pass

    # 系统包安装的 sivel 版：确认已安装后再卸载
    manager = sysenv.pkg_manager()
    check = None
    if manager == "apt":
        check = ["dpkg", "-s", "speedtest-cli"]
    elif manager == "apk":
        check = ["apk", "info", "-e", "speedtest-cli"]
    if check and shutil.which(check[0]):
        rc, _ = sysenv.run(check, timeout=30)
        if rc == 0:
            ok, out = sysenv.pkg_remove("speedtest-cli", timeout=300)
            if not ok:
                logger.warning("[speedtest] 卸载 sivel speedtest-cli 失败: %s", out)


def _do_install_binary():
    """在线程池中运行：自动安装 Ookla speedtest CLI（跨发行版）"""
    # 先移除不兼容的 sivel speedtest-cli（Python 版），避免参数冲突（仅在检测到时）
    try:
        _remove_sivel_cli()
    except Exception as e:                      # noqa: BLE001
        logger.warning("[speedtest] 检测/卸载 sivel speedtest-cli 失败: %s", e)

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

def _parse_ookla_output(stdout: str, stderr: str, want_type: str | None) -> dict | list:
    """逐行解析 Ookla CLI 输出：可能先输出若干 type=log 行，再输出结果 JSON。

    want_type 为 "result" 时只取 type=="result" 的对象；为 None 时取首个非 log 对象。
    log 行中的错误信息会作为异常抛出。
    """
    logs: list[str] = []
    found = None
    for line in (stdout or "").splitlines():
        line = line.strip()
        if not line or line[0] not in "{[":
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict) and obj.get("type") == "log":
            msg = obj.get("message") or ""
            if msg:
                logs.append(f"[{obj.get('level', 'log')}] {msg}")
            continue
        if isinstance(obj, dict) and "error" in obj and obj.get("type") != "result":
            logs.append(str(obj.get("error")))
            continue
        if want_type and not (isinstance(obj, dict) and obj.get("type") == want_type):
            continue
        found = obj

    if found is None:
        # 兼容多行美化输出：整体尝试解析一次
        raw = (stdout or "").strip()
        start = min([i for i in (raw.find("{"), raw.find("[")) if i >= 0], default=-1)
        if start >= 0:
            try:
                obj = json.loads(raw[start:])
                if not want_type or (isinstance(obj, dict) and obj.get("type") == want_type):
                    found = obj
            except json.JSONDecodeError:
                pass

    if found is None:
        detail = "；".join(logs) or (stderr or "").strip() or "speedtest 未返回任何数据"
        logger.error("[speedtest] 未获取到结果，stdout: %r，stderr: %r", stdout, stderr)
        raise RuntimeError(f"speedtest 报错：{detail}")
    for msg in logs:
        logger.info("[speedtest] CLI 日志: %s", msg)
    return found


def _do_list_servers() -> list[dict]:
    """获取附近服务器列表（同步）"""
    result = subprocess.run(
        [_BIN, "-L"] + _BASE_FLAGS,
        capture_output=True, text=True, timeout=30,
    )
    data = _parse_ookla_output(result.stdout, result.stderr, None)
    # 官方 CLI 返回格式：{"servers": [...]} 或直接为数组
    servers = data if isinstance(data, list) else data.get("servers", []) or []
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
    # Ookla CLI 会在结果前输出 type=log 行（License 提示/错误），逐行解析取 type=result
    data = _parse_ookla_output(result.stdout, result.stderr, "result")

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

    # 同一时间只允许一个测速/安装任务，避免并发跑满带宽或重复安装
    _lock = asyncio.Lock()

    async def on_startup(self):
        if await asyncio.to_thread(_is_official_cli):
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
        if await asyncio.to_thread(_check_binary):
            return True

        if not _arch():
            await self._fail(
                tip_msg,
                f"当前架构 {platform.machine()} 无官方静态包\n"
                "请手动安装: https://www.speedtest.net/apps/cli",
            )
            return False

        await tip_msg.edit("正在安装/替换为 Ookla 官方 speedtest CLI...")
        try:
            loop = asyncio.get_running_loop()
            await loop.run_in_executor(None, _do_install_binary)
        except Exception as e:
            logger.error("[speedtest] 自动安装失败: %s", e)
            await self._fail(
                tip_msg,
                f"自动安装失败：{e}\n"
                "请手动安装: https://www.speedtest.net/apps/cli",
            )
            return False

        if not await asyncio.to_thread(_check_binary):
            await self._fail(tip_msg, "安装后仍未找到 `speedtest`，请手动检查")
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

            if parts and not (parts[0] == "l" or parts[0].isdigit()):
                await self._tip(
                    event.chat_id,
                    "用法：\n"
                    "`#speedtest` — 自动选服务器测速\n"
                    "`#speedtest l` — 列出附近可用服务器\n"
                    "`#speedtest <ID>` — 指定服务器 ID 测速",
                    delay=8,
                )
                return

            if self._lock.locked():
                await self._tip(event.chat_id, "测速进行中，请稍后再试", delay=5)
                return

            async with self._lock:
                if not parts:
                    await self._cmd_run(event.chat_id, server_id=None)
                elif parts[0] == "l":
                    await self._cmd_list(event.chat_id)
                else:
                    await self._cmd_run(event.chat_id, server_id=int(parts[0]))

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
            await self._fail(tip, "未获取到服务器列表")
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
        try:
            await tip.delete()
        except Exception:
            pass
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

    async def _fail(self, tip_msg, text: str, delay: int = 8):
        """把提示消息改为错误信息，短暂停留后删除"""
        try:
            await tip_msg.edit(text)
        except Exception:
            pass
        await asyncio.sleep(delay)
        try:
            await tip_msg.delete()
        except Exception:
            pass

    async def _tip(self, chat_id: int, text: str, delay: int = 5):
        msg = await self.client.send_message(chat_id, text)
        await asyncio.sleep(delay)
        try:
            await msg.delete()
        except Exception:
            pass
