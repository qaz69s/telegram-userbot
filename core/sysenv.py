"""
core/sysenv.py —— 跨发行版系统适配层

统一封装发行版差异，安装脚本和插件都从这里取系统信息，避免散落的
`apt-get` / `systemctl` 硬编码。

覆盖范围:
  包管理器 : apk(Alpine) / apt-get(Debian,Ubuntu) / dnf,yum(RHEL 系) / pacman(Arch) / zypper(SUSE)
  服务管理 : systemd / OpenRC(Alpine,Gentoo) / runit / s6 / SysVinit
  C 运行库 : glibc / musl(Alpine)

典型用法:
    from core import sysenv

    ok, out = sysenv.pkg_install("ffmpeg")          # 自动选用 apk / apt-get / ...
    cmd = sysenv.service_restart_argv("telegram-userbot")   # 自动选用 systemctl / rc-service
"""
from __future__ import annotations

import os
import platform
import shutil
import subprocess
from pathlib import Path
from typing import Iterable, Sequence

__all__ = [
    "is_musl",
    "distro_id",
    "pkg_manager",
    "is_root",
    "sudo_prefix",
    "run",
    "pkg_install",
    "pkg_remove",
    "apk_community_repo",
    "ensure_cmd",
    "install_hint",
    "init_system",
    "service_restart_argv",
]


# ── 发行版 / 运行库 ──────────────────────────────────────────

def is_musl() -> bool:
    """是否为 musl 系（Alpine 等）。musl 下没有 manylinux 轮子，部分包需要源码编译。"""
    if any(Path("/lib").glob("ld-musl-*.so.*")) or any(Path("/usr/lib").glob("ld-musl-*.so.*")):
        return True
    try:
        return platform.libc_ver()[0].lower() == "musl"
    except Exception:
        return False


def distro_id() -> str:
    """返回发行版 ID（alpine / debian / ubuntu / fedora / centos / arch / ...）"""
    if Path("/etc/alpine-release").exists():
        return "alpine"
    release = Path("/etc/os-release")
    if release.exists():
        try:
            for line in release.read_text(encoding="utf-8", errors="ignore").splitlines():
                if line.startswith("ID="):
                    return line.split("=", 1)[1].strip().strip('"').strip("'").lower()
        except Exception:
            pass
    return "unknown"


def pkg_manager() -> str:
    """返回可用的包管理器标识: apk / apt / dnf / yum / pacman / zypper / unknown"""
    for ident, binary in (
        ("apk", "apk"),
        ("apt", "apt-get"),
        ("dnf", "dnf"),
        ("yum", "yum"),
        ("pacman", "pacman"),
        ("zypper", "zypper"),
    ):
        if shutil.which(binary):
            return ident
    return "unknown"


# ── 权限 ────────────────────────────────────────────────────

def is_root() -> bool:
    try:
        return os.geteuid() == 0
    except AttributeError:      # Windows
        return False


def sudo_prefix() -> list[str]:
    """返回提权前缀: 已是 root → []；否则 sudo / doas；都没有 → []（由调用方报错）"""
    if is_root():
        return []
    for tool in ("sudo", "doas"):
        if shutil.which(tool):
            return [tool]
    return []


# ── 进程执行 ────────────────────────────────────────────────

def run(
    argv: Sequence[str],
    *,
    timeout: int = 600,
    env: dict | None = None,
    stdin: str | None = None,
) -> tuple[int, str]:
    """执行命令，返回 (returncode, 合并输出)。不抛异常，最坏返回 (-1, 错误描述)。"""
    full_env = os.environ.copy()
    if env:
        full_env.update(env)
    try:
        proc = subprocess.run(
            list(argv),
            capture_output=True,
            text=True,
            timeout=timeout,
            env=full_env,
            input=stdin,
        )
        out = (proc.stdout or "") + (proc.stderr or "")
        return proc.returncode, out.strip()
    except subprocess.TimeoutExpired:
        return -1, f"命令超时({timeout}s): {' '.join(argv)}"
    except FileNotFoundError:
        return -1, f"命令不存在: {argv[0]}"
    except Exception as exc:            # noqa: BLE001
        return -1, f"命令执行失败: {exc}"


def _tail(text: str, limit: int = 600) -> str:
    text = " ".join(text.split())
    return text[-limit:] if len(text) > limit else text


# ── 包管理 ──────────────────────────────────────────────────

def _pkg_cmd(action: str, names: list[str]) -> list[str] | None:
    manager = pkg_manager()
    if manager == "apk":
        # --no-cache: 不写本地索引，容器/小磁盘友好
        return ["apk", "add" if action == "install" else "del", "--no-cache", *names]
    if manager == "apt":
        if action == "install":
            return ["apt-get", "install", "-y", *names]
        return ["apt-get", "remove", "-y", *names]
    if manager in ("dnf", "yum"):
        return [manager, "install" if action == "install" else "remove", "-y", *names]
    if manager == "pacman":
        if action == "install":
            return ["pacman", "-S", "--noconfirm", "--needed", *names]
        return ["pacman", "-R", "--noconfirm", *names]
    if manager == "zypper":
        return ["zypper", "-n", "install" if action == "install" else "remove", *names]
    return None


def apk_community_repo() -> str:
    """推导 Alpine community 仓库地址（3.24.2 → .../v3.24/community）。

    Alpine 默认把 community 仓库注释掉，ffmpeg 等包都在 community 里，
    所以装不上时要能临时带 --repository 重试，而不是让插件直接失败。
    """
    try:
        ver = Path("/etc/alpine-release").read_text().strip()
    except Exception:
        return ""
    parts = ver.split(".")
    if len(parts) < 2 or not parts[0].isdigit():
        return ""
    return f"https://dl-cdn.alpinelinux.org/alpine/v{parts[0]}.{parts[1]}/community"


def pkg_install(packages: str | Iterable[str], *, timeout: int = 900) -> tuple[bool, str]:
    """安装系统包，返回 (是否成功, 输出尾部)。包名各发行版通用时直接传字符串即可。"""
    names = [packages] if isinstance(packages, str) else list(packages)
    cmd = _pkg_cmd("install", names)
    if not cmd:
        return False, f"未识别的包管理器（distro={distro_id()}）"
    if not is_root() and not sudo_prefix():
        return False, "需要 root 权限安装系统包（未找到 sudo / doas）"
    env = {"DEBIAN_FRONTEND": "noninteractive"} if pkg_manager() == "apt" else None
    rc, out = run(sudo_prefix() + cmd, timeout=timeout, env=env)
    if rc == 0:
        return True, _tail(out)

    # Alpine：community 仓库默认被注释掉，带 --repository 再试一次
    if pkg_manager() == "apk":
        repo = apk_community_repo()
        if repo:
            rc2, out2 = run(
                sudo_prefix() + ["apk", "add", "--no-cache", "--repository", repo, *names],
                timeout=timeout,
            )
            if rc2 == 0:
                return True, _tail(out2)
            out = f"{out} | community 仓库重试失败: {out2}"
    return False, _tail(out)


def pkg_remove(packages: str | Iterable[str], *, timeout: int = 300) -> tuple[bool, str]:
    """卸载系统包，返回 (是否成功, 输出尾部)。"""
    names = [packages] if isinstance(packages, str) else list(packages)
    cmd = _pkg_cmd("remove", names)
    if not cmd:
        return False, f"未识别的包管理器（distro={distro_id()}）"
    rc, out = run(sudo_prefix() + cmd, timeout=timeout)
    return rc == 0, _tail(out)


def ensure_cmd(command: str, packages: str | Iterable[str], *, timeout: int = 900) -> bool:
    """确保命令存在：缺了就用本机包管理器装上。"""
    if shutil.which(command):
        return True
    ok, _ = pkg_install(packages, timeout=timeout)
    return bool(shutil.which(command)) if ok else False


def install_hint(packages: str | Iterable[str]) -> str:
    """返回本机安装这些包的等价命令，用于给人看的错误提示。

    例：Debian → "apt-get install -y ffmpeg"；Alpine → "apk add --no-cache ffmpeg"
    """
    names = [packages] if isinstance(packages, str) else list(packages)
    cmd = _pkg_cmd("install", names) or ["apt-get", "install", "-y", *names]
    return " ".join(cmd)


# ── 服务管理 ────────────────────────────────────────────────

def init_system() -> str:
    """返回 init 系统: systemd / openrc / runit / s6 / sysv"""
    comm = ""
    try:
        comm = Path("/proc/1/comm").read_text().strip()
    except Exception:
        pass

    # 先看运行时目录（最可靠），再看 PID1：容器里 /proc/1 可能是宿主的 init
    if Path("/run/systemd/system").is_dir():
        return "systemd"
    if Path("/run/openrc").exists() or comm == "openrc-init":
        return "openrc"
    if comm in ("runit", "runsvdir") or Path("/etc/runit").is_dir():
        return "runit"
    if Path("/run/s6").exists() or shutil.which("s6-svscan"):
        return "s6"

    # 兜底：按可执行文件推断（chroot / 容器内常见）
    if shutil.which("rc-service") or shutil.which("rc-update"):
        return "openrc"
    if comm.startswith("systemd") or shutil.which("systemctl"):
        return "systemd"
    return "sysv"


def service_restart_argv(name: str) -> list[str]:
    """返回重启指定服务的命令（含必要的提权前缀）。无法识别时返回空列表。"""
    init = init_system()
    if init == "systemd":
        cmd = ["systemctl", "restart", name]
    elif init == "openrc":
        cmd = [shutil.which("rc-service") or "/sbin/rc-service", name, "restart"]
    elif init == "runit":
        cmd = ["sv", "restart", name]
    else:
        cmd = []
    if not cmd:
        return []
    return sudo_prefix() + cmd
