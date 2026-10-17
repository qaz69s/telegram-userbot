#!/bin/sh
# ============================================================
#  Telegram Userbot —— 一键安装入口（POSIX sh，任何发行版可用）
#
#  用法:
#    Debian/Ubuntu : bash <(curl -fsSL https://raw.githubusercontent.com/qaz69s/telegram-userbot/main/install.sh)
#    Alpine        : wget -qO- https://raw.githubusercontent.com/qaz69s/telegram-userbot/main/install.sh | sh
#    BusyBox/其他   : curl -fsSL .../install.sh | sh
# ============================================================
set -eu

REPO_OWNER="qaz69s"
REPO_NAME="telegram-userbot"
INSTALL_DIR="${1:-${HOME}/telegram-userbot}"

# 兼容老式 shell 的 echo -e
printf '\033[34m  ℹ\033[0m 目标目录: \033[36m%s\033[0m\n' "$INSTALL_DIR"

# ── 1. 确认 git / bash（Alpine 默认都没有） ───────────────────
ensure_cmd() {
    cmd="$1"; shift
    command -v "$cmd" >/dev/null 2>&1 && return 0
    echo "  ℹ 缺少 $cmd，尝试自动安装..."
    if command -v apk >/dev/null 2>&1; then
        apk add --no-cache "$@" >/dev/null 2>&1 || true
    elif command -v apt-get >/dev/null 2>&1; then
        apt-get update -qq >/dev/null 2>&1 || true
        apt-get install -y "$@" >/dev/null 2>&1 || true
    elif command -v dnf >/dev/null 2>&1; then
        dnf install -y "$@" >/dev/null 2>&1 || true
    elif command -v yum >/dev/null 2>&1; then
        yum install -y "$@" >/dev/null 2>&1 || true
    elif command -v pacman >/dev/null 2>&1; then
        pacman -S --noconfirm --needed "$@" >/dev/null 2>&1 || true
    fi
    command -v "$cmd" >/dev/null 2>&1
}

ensure_cmd git git || { echo "  ✘ 无法安装 git，请手动安装后重试"; exit 1; }
ensure_cmd bash bash || { echo "  ✘ 无法安装 bash，请手动安装后重试"; exit 1; }

# ── 2. 克隆仓库 ──────────────────────────────────────────────
if [ -d "$INSTALL_DIR" ]; then
    echo "  ℹ 目录已存在，尝试更新代码..."
    cd "$INSTALL_DIR"
    if git diff --quiet 2>/dev/null && git diff --cached --quiet 2>/dev/null; then
        # 显式关闭 rebase/autostash：本地有改动时 autostash 会留下 <<<<<<< 冲突标记
        git -c pull.rebase=false pull --ff-only || \
            echo "  ℹ 无法快进更新（本地或远端有分叉），继续用当前代码"
    else
        echo "  ℹ 检测到本地未提交改动，跳过自动更新（不影响安装）"
    fi
else
    echo "  ℹ 克隆仓库..."
    git clone "https://github.com/${REPO_OWNER}/${REPO_NAME}.git" "$INSTALL_DIR"
    cd "$INSTALL_DIR"
fi

# ── 3. 交给 setup.sh（bash，负责发行版适配） ─────────────────
echo "  ℹ 启动安装向导..."

# 用 | sh 安装时 stdin 是管道，读完即 EOF：把 stdin 接回终端，
# 否则 setup.sh 的交互菜单会立刻 EOF 退出（表现为"菜单闪一下就没了"）
if [ -e /dev/tty ] && (exec </dev/tty) 2>/dev/null; then
    exec bash setup.sh </dev/tty
fi

echo "  ⚠ 没有可用终端，安装向导需要交互，请改用："
echo "     git clone https://github.com/qaz69s/telegram-userbot.git && cd telegram-userbot && bash setup.sh"
exec bash setup.sh
