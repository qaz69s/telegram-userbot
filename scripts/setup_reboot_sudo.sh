#!/bin/bash
# 为当前运行 bot 的用户配置免密重启权限（#reboot 插件需要）
# 用法: sudo bash scripts/setup_reboot_sudo.sh [username]
#      Alpine: su -c 'bash scripts/setup_reboot_sudo.sh'
set -euo pipefail

SERVICE="telegram-userbot"
SUDOERS_FILE="/etc/sudoers.d/telegram-userbot-reboot"

# ── 探测 init 系统 ────────────────────────────────────────────
PID1="$(cat /proc/1/comm 2>/dev/null || true)"
if [ -d /run/systemd/system ] || [ "$PID1" = "systemd" ]; then
    INIT="systemd"
    SERVICE_CMD="$(command -v systemctl || echo /bin/systemctl) restart $SERVICE"
elif [ "$PID1" = "openrc-init" ] || [ -d /run/openrc ] || command -v rc-service >/dev/null 2>&1; then
    INIT="openrc"
    SERVICE_CMD="$(command -v rc-service || echo /sbin/rc-service) $SERVICE restart"
else
    INIT="unknown"
fi

# ── 识别运行 bot 的用户 ───────────────────────────────────────
BOT_USER="${1:-}"
if [ -z "$BOT_USER" ]; then
    if [ "$INIT" = "systemd" ]; then
        BOT_USER="$(systemctl show "$SERVICE" --property=User --value 2>/dev/null || true)"
    elif [ "$INIT" = "openrc" ]; then
        # OpenRC 服务脚本里的 command_user="user:group"
        BOT_USER="$(sed -n 's/^command_user="\?\([^:"]*\).*/\1/p' "/etc/init.d/$SERVICE" 2>/dev/null | head -n1 || true)"
    fi
fi
[ -z "$BOT_USER" ] && BOT_USER="${SUDO_USER:-$(logname 2>/dev/null || echo '')}"

if [ -z "$BOT_USER" ]; then
    echo "无法自动识别用户，请手动指定："
    echo "   bash scripts/setup_reboot_sudo.sh <username>"
    exit 1
fi

if [ "$INIT" = "unknown" ]; then
    echo "未识别的 init 系统（既不是 systemd 也不是 OpenRC），#reboot 无需配置 sudoers"
    exit 1
fi

if [ "$BOT_USER" = "root" ]; then
    rm -f "$SUDOERS_FILE"
    echo "bot 以 root 运行，#reboot 无需免密配置"
    exit 0
fi

if ! command -v visudo >/dev/null 2>&1; then
    echo "未安装 sudo / visudo（Alpine: apk add sudo 后再运行本脚本）"
    exit 1
fi

RULE="$BOT_USER ALL=(ALL) NOPASSWD: $SERVICE_CMD"
echo "$RULE" > "$SUDOERS_FILE"
chmod 440 "$SUDOERS_FILE"

# 验证语法
if visudo -cf "$SUDOERS_FILE" >/dev/null 2>&1; then
    echo "已为用户 [$BOT_USER] 配置免密重启权限（$INIT）"
else
    rm -f "$SUDOERS_FILE"
    echo "sudoers 语法错误，已回滚"
    exit 1
fi
