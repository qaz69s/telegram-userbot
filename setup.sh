#!/bin/bash
# ============================================================
#  Telegram Userbot —— 一键交互式安装脚本
#  用法: bash setup.sh        （Alpine: apk add bash 后执行）
#  支持: Debian/Ubuntu(systemd+apt) · Alpine(OpenRC+apk) ·
#        RHEL 系(dnf/yum) · Arch(pacman) · SUSE(zypper)
# ============================================================

# 被 sh / ash / dash 调用时，先补齐 bash 再重新执行（Alpine 默认没 bash）
if [ -z "${BASH_VERSION:-}" ]; then
    command -v apk      >/dev/null 2>&1 && apk add --no-cache bash >/dev/null 2>&1
    command -v apt-get  >/dev/null 2>&1 && apt-get install -y bash >/dev/null 2>&1
    if command -v bash >/dev/null 2>&1; then
        exec bash "$0" "$@"
    fi
    echo "需要 bash 才能运行本脚本，请先安装（Alpine: apk add bash）" >&2
    exit 1
fi

set -euo pipefail

# 交互式向导必须有终端：被 "| sh" 或 "< /dev/null" 调用时 stdin 已 EOF，
# 这里把 fd 0 重新接到控制终端，避免菜单一闪就退出
if [ ! -t 0 ] && [ -e /dev/tty ] && (exec < /dev/tty) 2>/dev/null; then
    exec < /dev/tty
fi

# ── 颜色 ─────────────────────────────────────────────────────
R="\033[31m"; G="\033[32m"; Y="\033[33m"
B="\033[34m"; C="\033[36m"; W="\033[1m";  X="\033[0m"
OK="  ${G}✔${X}"; ERR="  ${R}✘${X}"; INFO="  ${B}ℹ${X}"; ASK="  ${C}?${X}"

BOT_DIR="$(cd "$(dirname "$0")" && pwd)"
VENV_DIR="$BOT_DIR/.venv"
PYTHON_BIN="$(command -v python3 || command -v python || true)"
SERVICE_NAME="telegram-userbot"

# ── 发行版 / init 系统探测 ────────────────────────────────────
DISTRO="unknown"; PKG=""; INIT=""; LIBC="glibc"; SUDO=""
RC_SERVICE=""

detect_env() {
    # 发行版 → 包管理器
    if [ -f /etc/alpine-release ]; then
        DISTRO="alpine"; PKG="apk"
    elif command -v apt-get >/dev/null 2>&1; then
        DISTRO="debian"; PKG="apt"
    elif command -v dnf >/dev/null 2>&1; then
        DISTRO="rhel";  PKG="dnf"
    elif command -v yum >/dev/null 2>&1; then
        DISTRO="rhel";  PKG="yum"
    elif command -v pacman >/dev/null 2>&1; then
        DISTRO="arch";  PKG="pacman"
    elif command -v zypper >/dev/null 2>&1; then
        DISTRO="suse";  PKG="zypper"
    fi

    # C 运行库（musl = Alpine，manylinux 轮子不可用，需要编译依赖）
    if ls /lib/ld-musl-*.so.* >/dev/null 2>&1 || ls /usr/lib/ld-musl-*.so.* >/dev/null 2>&1; then
        LIBC="musl"
    fi

    # init 系统
    local pid1=""
    [ -r /proc/1/comm ] && pid1="$(cat /proc/1/comm 2>/dev/null || true)"
    # 先看运行时目录（最可靠），再看 PID1：容器里 /proc/1 可能是宿主的 init
    if [ -d /run/systemd/system ]; then
        INIT="systemd"
    elif [ -d /run/openrc ] || [ "$pid1" = "openrc-init" ] || command -v rc-service >/dev/null 2>&1; then
        INIT="openrc"
    elif [ "$pid1" = "systemd" ] || command -v systemctl >/dev/null 2>&1; then
        INIT="systemd"
    else
        INIT="sysv"
    fi
    RC_SERVICE="$(command -v rc-service 2>/dev/null || echo /sbin/rc-service)"

    # 提权命令（Alpine 默认不带 sudo，需 root 执行或用 doas）
    if [ "$(id -u)" -eq 0 ]; then
        SUDO=""
    elif command -v sudo >/dev/null 2>&1; then
        SUDO="sudo"
    elif command -v doas >/dev/null 2>&1; then
        SUDO="doas"
    else
        SUDO=""
    fi
}

# Alpine community 仓库地址（默认被注释掉，ffmpeg 等都在里面）
apk_community_repo() {
    local ver branch
    ver="$(cat /etc/alpine-release 2>/dev/null || true)"
    [ -z "$ver" ] && return 1
    branch="v$(echo "$ver" | cut -d. -f1-2)"
    echo "https://dl-cdn.alpinelinux.org/alpine/${branch}/community"
}

# 安装系统包：pkg_add ffmpeg / pkg_add python3 py3-pip
pkg_add() {
    case "$PKG" in
        apk)
            $SUDO apk add --no-cache "$@" && return 0
            local repo
            repo="$(apk_community_repo)" || return 1
            $SUDO apk add --no-cache --repository "$repo" "$@"
            ;;
        apt)     DEBIAN_FRONTEND=noninteractive $SUDO apt-get install -y "$@" ;;
        dnf|yum) $SUDO "$PKG" install -y "$@" ;;
        pacman)  $SUDO pacman -S --noconfirm --needed "$@" ;;
        zypper)  $SUDO zypper -n install "$@" ;;
        *)       return 1 ;;
    esac
}

pkg_update() {
    case "$PKG" in
        apk)     $SUDO apk update >/dev/null 2>&1 || true ;;
        apt)     $SUDO apt-get update -qq ;;
        dnf)     $SUDO dnf -q makecache >/dev/null 2>&1 || true ;;
        yum)     $SUDO yum -q makecache >/dev/null 2>&1 || true ;;
        pacman)  $SUDO pacman -Sy --noconfirm >/dev/null 2>&1 || true ;;
        zypper)  $SUDO zypper -q refresh >/dev/null 2>&1 || true ;;
    esac
}

need_root() {
    if [ "$(id -u)" -ne 0 ] && [ -z "$SUDO" ]; then
        echo -e "${ERR} 需要 root 权限，请用以下方式重跑："
        if [ "$PKG" = "apk" ]; then
            echo -e "${INFO} ${C}su -c 'bash $BOT_DIR/setup.sh'${X}"
        else
            echo -e "${INFO} ${C}sudo bash $BOT_DIR/setup.sh${X}"
        fi
        return 1
    fi
    return 0
}

detect_env

# ── 工具函数 ──────────────────────────────────────────────────
section() { echo -e "\n${W}══════ $* ══════${X}"; }
pause()   { read -rp "  按 Enter 继续..." _; }

require_python() {
    if [ -z "$PYTHON_BIN" ]; then
        echo -e "${INFO} 未找到 Python3，尝试自动安装... (包管理器: ${C}${PKG}${X})"
        pkg_update || true
        case "$PKG" in
            apk)     pkg_add python3 py3-pip ;;
            apt)     pkg_add python3 python3-venv python3-pip ;;
            dnf|yum) pkg_add python3 python3-pip ;;
            pacman)  pkg_add python python-pip ;;
            zypper)  pkg_add python3 python3-pip ;;
            *)       echo -e "${ERR} 无法自动安装 Python3，请手动安装后重试"; exit 1 ;;
        esac
        PYTHON_BIN="$(command -v python3 || command -v python || true)"
        if [ -z "$PYTHON_BIN" ]; then
            echo -e "${ERR} Python3 安装失败，请手动安装后重试"
            exit 1
        fi
        echo -e "${OK} Python3 已安装"
    fi
    PY_VER=$($PYTHON_BIN -c "import sys; print(sys.version_info[:2])" 2>/dev/null)
    echo -e "${OK} Python: $($PYTHON_BIN --version)  ($PYTHON_BIN)"
    echo -e "${OK} 系统: ${C}${DISTRO}${X} / 包管理器: ${C}${PKG}${X} / init: ${C}${INIT}${X} / libc: ${C}${LIBC}${X}"

    # 确保 venv / ensurepip 可用（Debian 需 python3-venv，Alpine 需 py3-pip）
    if ! $PYTHON_BIN -m ensurepip --version &>/dev/null; then
        echo -e "${INFO} 检测到缺少 venv/pip，尝试自动安装..."
        PY_VER_SHORT=$($PYTHON_BIN -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')")
        case "$PKG" in
            apk)     pkg_add py3-pip || true ;;
            apt)     pkg_add "python${PY_VER_SHORT}-venv" 2>/dev/null || pkg_add python3-venv || true ;;
            dnf|yum) pkg_add python3-pip || true ;;
            pacman)  pkg_add python-pip || true ;;
            zypper)  pkg_add python3-pip || true ;;
        esac
        if ! $PYTHON_BIN -m ensurepip --version &>/dev/null; then
            echo -e "${ERR} 无法自动安装 venv/pip，请手动安装后重试"
            exit 1
        fi
        echo -e "${OK} venv/pip 安装完成"
    fi
}

# musl(Alpine) 等无预编译轮子的环境，编译 C 扩展需要这些
install_build_deps() {
    echo -e "${INFO} 安装编译依赖..."
    case "$PKG" in
        apk)     pkg_add build-base python3-dev libffi-dev openssl-dev zlib-dev jpeg-dev ;;
        apt)     pkg_add build-essential python3-dev libffi-dev libssl-dev zlib1g-dev libjpeg-dev ;;
        dnf|yum) pkg_add gcc gcc-c++ make python3-devel libffi-devel openssl-devel zlib-devel libjpeg-turbo-devel ;;
        pacman)  pkg_add base-devel libffi openssl zlib libjpeg-turbo ;;
        zypper)  pkg_add gcc gcc-c++ make python3-devel libffi-devel libopenssl-devel zlib-devel ;;
        *)       return 1 ;;
    esac
}

install_deps() {
    local req="$BOT_DIR/requirements.txt"
    local log="$BOT_DIR/data/pip-install.log"
    mkdir -p "$BOT_DIR/data"

    # requirements.txt 若残留 git 冲突标记（pull/stash 冲突），pip 会报
    # "Invalid requirement: '<<<<<<< Updated upstream'"，先修掉再装
    if grep -q '^<<<<<<<' "$req" 2>/dev/null; then
        echo -e "${ERR} requirements.txt 存在 git 冲突标记，先修复该文件"
        cp -f "$req" "$req.conflict"
        echo -e "${INFO} 已备份为 ${C}$req.conflict${X}"
        if [ -d "$BOT_DIR/.git" ] && git -C "$BOT_DIR" checkout HEAD -- requirements.txt 2>/dev/null; then
            echo -e "${OK} 已用仓库版本还原 requirements.txt"
        else
            grep -vE '^(<{7}|={7}|>{7})' "$req.conflict" > "$req"
            echo -e "${OK} 已剔除冲突标记行"
        fi
    fi

    echo -e "${INFO} 安装依赖（可能需要一两分钟）..."
    if [ "$LIBC" = "musl" ]; then
        echo -e "${INFO} 检测到 musl 环境（Alpine），部分包需源码编译，首次安装较慢"
    fi

    pip install --upgrade pip -q || true

    if pip install -r "$req" -q 2>"$log"; then
        echo -e "${OK} 依赖安装完成"
        rm -f "$log"
        return
    fi

    # 只有真正的编译类失败才值得装 gcc 等编译依赖；
    # 缺 Rust 编译器（cryptg 专属）装 gcc 也没用，直接跳 Rust 分支
    local need_build=0
    if grep -qiE "Failed building wheel|Python\.h|fatal error: .*\.h|error: command .*(gcc|clang|cc)" "$log"; then
        need_build=1
    fi
    if grep -qi "can't find Rust compiler" "$log"; then
        need_build=0
    fi

    if [ "$need_build" = "1" ]; then
        echo -e "${INFO} 直接安装失败，安装编译依赖后重试..."
        tail -n 5 "$log" | sed 's/^/      /' || true
        install_build_deps || true
        if pip install -r "$req" 2>"$log"; then
            echo -e "${OK} 依赖安装完成（源码编译）"
            rm -f "$log"
            return
        fi
    fi

    # 仍失败：musl(Alpine) 下 cryptg 是 Rust 扩展，需要 Rust 工具链
    if [ "$LIBC" = "musl" ] && grep -qi 'cryptg' "$log"; then
        echo -e "${INFO} cryptg 在 musl 上需要 Rust 工具链编译（约 +660MB，5-10 分钟）"
        if _want_cryptg; then
            echo -e "${INFO} 安装 Rust 工具链..."
            case "$PKG" in
                apk)     pkg_add rust cargo openssl-dev ;;
                apt)     pkg_add rustc cargo libssl-dev ;;
                dnf|yum) pkg_add rust cargo openssl-devel ;;
                pacman)  pkg_add rust openssl ;;
                zypper)  pkg_add rust cargo libopenssl-devel ;;
            esac
            # 小内存机器限制编译并行度，避免 OOM
            export CARGO_BUILD_JOBS="${CARGO_BUILD_JOBS:-2}"
            if pip install -r "$req" -q 2>"$log"; then
                echo -e "${OK} 依赖安装完成（含 cryptg）"
                rm -f "$log"
                return
            fi
            echo -e "${ERR} cryptg 编译失败，退回不含 cryptg 安装"
        else
            echo -e "${INFO} 跳过 cryptg（纯 Python 加密，功能不受影响）"
        fi
    fi

    # 兜底：跳过 cryptg 安装，保证 bot 能跑起来
    echo -e "${INFO} 安装不含 cryptg 的依赖..."
    local nocryptg="$VENV_DIR/requirements-nocryptg.txt"
    grep -vi '^cryptg' "$req" > "$nocryptg"
    if pip install -r "$nocryptg" -q; then
        rm -f "$nocryptg" "$log"
        echo -e "${OK} 依赖安装完成（不含 cryptg）"
    else
        echo -e "${ERR} 依赖安装失败，完整日志: ${C}$log${X}"
        echo -e "${INFO} Alpine 用户可先执行: ${C}apk add build-base python3-dev libffi-dev openssl-dev${X} 后重试"
        return 1
    fi
}

# 是否编译安装 cryptg：环境变量 TGUB_CRYPTG=1/0 可强制，交互式默认 No
_want_cryptg() {
    case "${TGUB_CRYPTG:-}" in
        1|y|Y|yes|true)  return 0 ;;
        0|n|N|no|false)  return 1 ;;
    esac
    [ -t 0 ] || return 1        # 非交互（管道安装）默认跳过
    local ans
    read -rp "  是否编译安装 cryptg？[y/N]: " ans || true
    case "$ans" in y|Y|yes|YES) return 0 ;; *) return 1 ;; esac
}

setup_venv() {
    if [ ! -f "$VENV_DIR/bin/activate" ]; then
        if [ -d "$VENV_DIR" ]; then
            echo -e "${INFO} 虚拟环境不完整，重新创建..."
            rm -rf "$VENV_DIR"
        else
            echo -e "${INFO} 创建虚拟环境..."
        fi
        $PYTHON_BIN -m venv "$VENV_DIR"
        echo -e "${OK} 虚拟环境: $VENV_DIR"
    else
        echo -e "${OK} 虚拟环境已存在"
    fi
    # shellcheck disable=SC1091
    source "$VENV_DIR/bin/activate"
}

init_env() {
    if [ ! -f "$BOT_DIR/.env" ]; then
        cp "$BOT_DIR/.env.example" "$BOT_DIR/.env"
        echo -e "${OK} 已创建 .env 配置文件"
    else
        echo -e "${OK} .env 已存在"
    fi
    mkdir -p "$BOT_DIR/data" "$BOT_DIR/sessions"

    # ── 命令前缀 ────────────────────────────────────────────
    echo ""
    echo -e "  ${W}命令前缀${X}：用于触发 Bot 命令（如 #ai、#help）"
    echo -e "  常用选择：${C}#  /  !  .${X}"
    read -rp "$(echo -e "  ${ASK} 输入命令前缀 [默认: #]: ")" _PREFIX
    _PREFIX="${_PREFIX:-#}"
    if grep -q "^CMD_PREFIX=" "$BOT_DIR/.env" 2>/dev/null; then
        sed -i "s|^CMD_PREFIX=.*|CMD_PREFIX=${_PREFIX}|" "$BOT_DIR/.env"
    else
        echo "CMD_PREFIX=${_PREFIX}" >> "$BOT_DIR/.env"
    fi
    echo -e "${OK} 命令前缀已设为: ${C}${_PREFIX}${X}"
}

# ── 账号管理菜单 ──────────────────────────────────────────────
account_menu() {
    section "账号管理"
    # 激活 venv
    source "$VENV_DIR/bin/activate"
    cd "$BOT_DIR"

    while true; do
        echo ""
        echo -e "  ${W}请选择操作:${X}"
        echo -e "    ${C}1.${X} 首次登录 / 检查当前 session"
        echo -e "    ${C}2.${X} 重新登录（session 失效时使用）"
        echo -e "    ${C}3.${X} 添加 / 激活账号（多账号支持）"
        echo -e "    ${C}4.${X} 查看所有已保存账号"
        echo -e "    ${C}5.${X} 退出登录（从多账号列表删除）"
        echo -e "    ${C}q.${X} 跳过，直接启动"
        echo ""
        read -rp "$(echo -e "  ${ASK} 输入选项: ")" choice

        case "$choice" in
            1) python scripts/auth.py ;;
            2) python scripts/auth.py --reauth ;;
            3) python scripts/auth.py --switch ;;
            4) python scripts/auth.py --list ;;
            5) python scripts/auth.py --logout ;;
            q|Q) break ;;
            *) echo -e "${ERR} 无效选项" ;;
        esac
    done
}

# ── 启动方式菜单 ──────────────────────────────────────────────
launch_menu() {
    section "启动方式"
    echo ""
    echo -e "  ${W}选择运行模式:${X}"
    echo -e "    ${C}1.${X} 前台运行（测试用，关闭终端即停止）"
    echo -e "    ${C}2.${X} screen 后台保活（无需 root）"
    echo -e "    ${C}3.${X} 系统服务（推荐生产，systemd / OpenRC，需要 root）"
    echo -e "    ${C}q.${X} 暂不启动"
    echo ""
    read -rp "$(echo -e "  ${ASK} 输入选项: ")" choice

    source "$VENV_DIR/bin/activate"
    cd "$BOT_DIR"

    case "$choice" in
        1)
            echo -e "${INFO} 前台启动（Ctrl+C 停止）..."
            python main.py
            ;;
        2)
            if ! command -v screen &>/dev/null; then
                echo -e "${INFO} 正在安装 screen..."
                pkg_add screen -q >/dev/null 2>&1 \
                    || pkg_add screen >/dev/null 2>&1 \
                    || { echo -e "${ERR} 请手动安装 screen（Alpine: apk add screen）"; return; }
            fi
            # 停掉旧的
            screen -S "$SERVICE_NAME" -X quit 2>/dev/null || true
            # 用循环包裹，#reboot 退出后自动重新拉起
            screen -S "$SERVICE_NAME" -d -m bash -c \
                "while true; do source $VENV_DIR/bin/activate && cd $BOT_DIR && python main.py; sleep 2; done"
            sleep 1
            if screen -list | grep -q "$SERVICE_NAME"; then
                echo -e "${OK} 已在 screen 后台启动"
                echo -e "${INFO} 查看日志:  ${C}screen -r $SERVICE_NAME${X}"
                echo -e "${INFO} 脱离窗口:  ${C}Ctrl+A D${X}"
                # screen 模式不需要 sudo 重启，#reboot 直接 os._exit 即可
                # 此处仅提示
                echo -e "${INFO} ${C}#reboot${X} 指令在 screen 模式下可用（bot 退出后自动重新拉起）"
            else
                echo -e "${ERR} screen 启动失败，请检查日志: data/bot.log"
            fi
            ;;
        3)
            install_service
            ;;
        q|Q)
            echo -e "${INFO} 稍后可用以下命令启动:"
            echo -e "    ${C}source $VENV_DIR/bin/activate && cd $BOT_DIR && python main.py${X}"
            ;;
        *)
            echo -e "${ERR} 无效选项"
            ;;
    esac
}

# ── 服务安装（systemd / OpenRC） ──────────────────────────────
RUN_USER="$(logname 2>/dev/null || echo root)"

install_service() {
    # 目录属主校验：服务用户必须能写项目目录，否则退回 root
    local dir_owner
    dir_owner="$(stat -c %U "$BOT_DIR" 2>/dev/null || echo root)"
    if [ "$RUN_USER" != "root" ] && [ "$dir_owner" != "$RUN_USER" ]; then
        echo -e "${INFO} 项目目录属主为 ${C}${dir_owner}${X}，服务将以 root 运行"
        RUN_USER="root"
    fi

    case "$INIT" in
        systemd) install_systemd ;;
        openrc)  install_openrc ;;
        *)
            echo -e "${ERR} 未识别的 init 系统（$INIT），无法注册开机自启服务"
            echo -e "${INFO} 请改用 screen 模式，或手动编写服务脚本"
            ;;
    esac
}

install_systemd() {
    need_root || return

    VENV_PYTHON="$VENV_DIR/bin/python"
    SERVICE_FILE="/etc/systemd/system/${SERVICE_NAME}.service"

    cat > "$SERVICE_FILE" <<EOF
[Unit]
Description=Telegram Userbot
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=$RUN_USER
WorkingDirectory=$BOT_DIR
ExecStart=$VENV_PYTHON $BOT_DIR/main.py
Restart=always
RestartSec=5
StandardOutput=journal
StandardError=journal
Environment=PYTHONUNBUFFERED=1
Environment=PYTHONUTF8=1
Environment=PYTHONIOENCODING=utf-8
Environment=TGUB_INIT=systemd
Environment=TGUB_SERVICE=$SERVICE_NAME

[Install]
WantedBy=multi-user.target
EOF

    systemctl daemon-reload
    systemctl enable "$SERVICE_NAME"
    systemctl restart "$SERVICE_NAME"
    sleep 2

    if systemctl is-active --quiet "$SERVICE_NAME"; then
        echo -e "${OK} systemd 服务已启动: ${SERVICE_NAME}"
    else
        echo -e "${ERR} 服务启动失败，查看详情:"
        echo -e "    ${C}journalctl -u $SERVICE_NAME -n 30${X}"
        return
    fi

    # 顺带配置 #reboot 插件所需的免密 sudo 权限
    setup_reboot_sudo "$RUN_USER"

    echo ""
    echo -e "  ${W}常用命令:${X}"
    echo -e "    查看状态:  ${C}systemctl status $SERVICE_NAME${X}"
    echo -e "    实时日志:  ${C}journalctl -u $SERVICE_NAME -f${X}"
    echo -e "    重启服务:  ${C}systemctl restart $SERVICE_NAME${X}"
    echo -e "    停止服务:  ${C}systemctl stop $SERVICE_NAME${X}"
}

# ── OpenRC 服务（Alpine） ─────────────────────────────────────
install_openrc() {
    need_root || return

    local venv_python="$VENV_DIR/bin/python"
    local service_file="/etc/init.d/${SERVICE_NAME}"
    local run_group
    run_group="$(id -gn "$RUN_USER" 2>/dev/null || echo "$RUN_USER")"

    cat > "$service_file" <<EOF
#!/sbin/openrc-run
# Telegram Userbot —— OpenRC 服务脚本（Alpine Linux）

name="${SERVICE_NAME}"
description="Telegram Userbot"

command="${venv_python}"
command_args="${BOT_DIR}/main.py"
command_user="${RUN_USER}:${run_group}"
directory="${BOT_DIR}"

# 用 supervise-daemon 守护，退出后自动拉起（等价 systemd Restart=always）
supervisor="supervise-daemon"
respawn_delay=5
respawn_max=0

output_log="${BOT_DIR}/data/service.log"
error_log="${BOT_DIR}/data/service.err.log"

export PYTHONUNBUFFERED=1
export PYTHONUTF8=1
export PYTHONIOENCODING=utf-8
# 供 #reboot 插件识别运行模式与服务名
export TGUB_INIT="openrc"
export TGUB_SERVICE="${SERVICE_NAME}"

depend() {
    # use 而非 need：networking 起不来时也允许启动，bot 自己会重试连接
    use net
    after firewall
}
EOF
    chmod 755 "$service_file"

    mkdir -p "$BOT_DIR/data"
    touch "$BOT_DIR/data/service.log" "$BOT_DIR/data/service.err.log"
    if [ "$RUN_USER" != "root" ]; then
        chown -R "$RUN_USER:$run_group" "$BOT_DIR/data" 2>/dev/null || true
    fi

    $SUDO rc-update add "$SERVICE_NAME" default >/dev/null 2>&1 || true
    $SUDO "$RC_SERVICE" "$SERVICE_NAME" restart >/dev/null 2>&1 \
        || $SUDO "$RC_SERVICE" "$SERVICE_NAME" start >/dev/null 2>&1 || true
    sleep 2

    if $SUDO "$RC_SERVICE" "$SERVICE_NAME" status >/dev/null 2>&1; then
        echo -e "${OK} OpenRC 服务已启动: ${SERVICE_NAME}"
    else
        echo -e "${ERR} 服务启动失败，查看详情:"
        echo -e "    ${C}tail -n 30 $BOT_DIR/data/service.err.log${X}"
        return
    fi

    setup_reboot_sudo "$RUN_USER"

    echo ""
    echo -e "  ${W}常用命令:${X}"
    echo -e "    查看状态:  ${C}rc-service $SERVICE_NAME status${X}"
    echo -e "    实时日志:  ${C}tail -f $BOT_DIR/data/service.log${X}"
    echo -e "    重启服务:  ${C}rc-service $SERVICE_NAME restart${X}"
    echo -e "    停止服务:  ${C}rc-service $SERVICE_NAME stop${X}"
    echo -e "    开机自启:  ${C}rc-update add $SERVICE_NAME default${X}"
}

# ── #reboot 插件免密 sudo 配置 ────────────────────────────────
setup_reboot_sudo() {
    local run_user="${1:-$RUN_USER}"
    local sudoers_file="/etc/sudoers.d/telegram-userbot-reboot"
    local rule="" cmd_path=""

    echo -e "\n${INFO} 配置 #reboot 插件免密权限 (用户: $run_user)..."

    # 以 root 运行的服务不需要提权
    if [ "$run_user" = "root" ] || [ "$(id -u)" -eq 0 -a -z "$SUDO" ]; then
        rm -f "$sudoers_file" 2>/dev/null || true
        echo -e "${OK} bot 以 root 运行，#reboot 无需额外权限"
        return
    fi

    if [ "$INIT" = "openrc" ]; then
        cmd_path="$RC_SERVICE"
        rule="$run_user ALL=(ALL) NOPASSWD: $cmd_path $SERVICE_NAME restart"
    else
        cmd_path="$(command -v systemctl || echo /bin/systemctl)"
        rule="$run_user ALL=(ALL) NOPASSWD: $cmd_path restart $SERVICE_NAME"
    fi

    if ! command -v visudo >/dev/null 2>&1; then
        echo -e "${INFO} 未找到 sudo/visudo，#reboot 免密权限已跳过"
        echo -e "${INFO} Alpine 上可执行 ${C}apk add sudo${X} 后重跑本步骤"
        return
    fi

    echo "$rule" > "$sudoers_file"
    chmod 440 "$sudoers_file"

    if visudo -cf "$sudoers_file" &>/dev/null; then
        echo -e "${OK} #reboot 插件免密权限配置完成"
    else
        rm -f "$sudoers_file"
        echo -e "${ERR} sudoers 配置失败，#reboot 指令将无法使用"
        echo -e "${INFO} 可手动运行: ${C}bash scripts/setup_reboot_sudo.sh${X}"
    fi
}

# ── 安装流程 ──────────────────────────────────────────────────
do_install() {
    section "0 · 更新代码"
    if [ -d "$BOT_DIR/.git" ] && command -v git >/dev/null 2>&1; then
        echo -e "${INFO} 检测到 git 仓库，尝试拉取最新代码..."
        if git -C "$BOT_DIR" -c pull.rebase=false pull --ff-only -q 2>/dev/null; then
            echo -e "${OK} 代码已同步: ${C}$(git -C "$BOT_DIR" log --oneline -1)${X}"
        else
            echo -e "${INFO} git pull 未成功（本地有改动或无更新），继续用当前代码安装"
        fi
    else
        echo -e "${INFO} 非 git 目录，跳过代码更新"
    fi

    section "1 · 检查环境"
    require_python

    section "2 · 虚拟环境"
    setup_venv

    section "3 · 安装依赖"
    install_deps

    section "4 · 初始化配置"
    init_env

    section "5 · 账号登录"
    echo -e "${INFO} 首次使用需要先完成 Telegram 账号授权"
    echo -e "${INFO} 需要前往 ${C}https://my.telegram.org/apps${X} 获取 API_ID 和 API_HASH\n"
    account_menu

    section "6 · 启动服务"
    launch_menu

    section "✅ 安装完成"
    echo ""
    echo -e "  项目目录 : ${C}$BOT_DIR${X}"
    echo -e "  添加插件 : ${C}$BOT_DIR/plugins/${X}  （新建 .py 文件，继承 BasePlugin）"
    echo -e "  查看日志 : ${C}tail -f $BOT_DIR/data/bot.log${X}"
    echo -e "  账号管理 : ${C}source .venv/bin/activate && python scripts/auth.py --help${X}"
    echo ""
}

# ── 卸载 ──────────────────────────────────────────────────────
do_uninstall() {
    section "卸载确认"
    echo -e "  ${R}警告：此操作将删除以下内容：${X}"
    echo -e "    • systemd 服务 (${SERVICE_NAME})"
    echo -e "    • 虚拟环境 (.venv)"
    echo -e "    • 数据目录 (data/ 包括 session、数据库、日志)"
    echo -e "    • .env 配置文件"
    echo -e "    • sudoers 免密配置"
    echo -e "  插件代码 (plugins/) 和脚本文件不会删除"
    echo ""
    read -rp "$(echo -e "  ${ASK} 确认卸载？输入 yes 确认: ")" confirm
    if [ "$confirm" != "yes" ]; then
        echo -e "${INFO} 已取消"
        return
    fi

    # 停止并禁用服务（systemd / OpenRC）
    if [ "$INIT" = "openrc" ]; then
        $SUDO "$RC_SERVICE" "$SERVICE_NAME" stop >/dev/null 2>&1 && echo -e "${OK} 已停止服务"
        $SUDO rc-update del "$SERVICE_NAME" default >/dev/null 2>&1 || true
        rm -f "/etc/init.d/${SERVICE_NAME}"
        echo -e "${OK} 已删除 OpenRC 服务"
    else
        if systemctl is-active --quiet "$SERVICE_NAME" 2>/dev/null; then
            $SUDO systemctl stop "$SERVICE_NAME"
            echo -e "${OK} 已停止服务"
        fi
        if systemctl is-enabled --quiet "$SERVICE_NAME" 2>/dev/null; then
            $SUDO systemctl disable "$SERVICE_NAME"
        fi
        rm -f "/etc/systemd/system/${SERVICE_NAME}.service"
        $SUDO systemctl daemon-reload 2>/dev/null || true
        echo -e "${OK} 已删除 systemd 服务"
    fi

    # 删除 sudoers
    $SUDO rm -f "/etc/sudoers.d/telegram-userbot-reboot"
    echo -e "${OK} 已删除 sudoers 配置"

    # 删除虚拟环境
    rm -rf "$VENV_DIR"
    echo -e "${OK} 已删除虚拟环境"

    # 删除数据目录
    rm -rf "$BOT_DIR/data" "$BOT_DIR/sessions"
    echo -e "${OK} 已删除数据目录"

    # 删除 .env
    rm -f "$BOT_DIR/.env"
    echo -e "${OK} 已删除 .env 配置"

    echo ""
    echo -e "${OK} ${G}卸载完成！${X}"
    echo -e "  如需重新安装，请再次运行: ${C}bash setup.sh${X}"
}

# ── 添加新账号 ────────────────────────────────────────────────
do_add_account() {
    section "添加 Telegram 账号"
    echo -e "  ${INFO} 将登录新手机号并追加到 PHONES 列表"
    echo -e "  ${INFO} 已有账号不受影响，Bot 同时运行所有账号"
    echo ""

    source "$VENV_DIR/bin/activate"
    cd "$BOT_DIR"
    python scripts/auth.py --switch

    # 重启服务使新账号生效
    if [ "$INIT" = "openrc" ]; then
        if $SUDO "$RC_SERVICE" "$SERVICE_NAME" status >/dev/null 2>&1; then
            $SUDO "$RC_SERVICE" "$SERVICE_NAME" restart && \
                echo -e "${OK} 服务已重启，新账号已加入" || \
                echo -e "${INFO} 请手动重启: ${C}rc-service $SERVICE_NAME restart${X}"
        fi
    else
        if systemctl is-active --quiet "$SERVICE_NAME" 2>/dev/null; then
            $SUDO systemctl restart "$SERVICE_NAME" && \
                echo -e "${OK} 服务已重启，新账号已加入" || \
                echo -e "${INFO} 请手动重启: ${C}systemctl restart $SERVICE_NAME${X}"
        fi
    fi
}

# ── 管理菜单 ──────────────────────────────────────────────────
manage_menu() {
    while true; do
        section "管理菜单"
        echo ""
        echo -e "  ${W}请选择操作：${X}"
        echo -e "    ${C}1.${X} 重新安装（保留插件，重建环境和配置）"
        echo -e "    ${C}2.${X} 添加新账号（追加到多账号列表）"
        echo -e "    ${C}3.${X} 管理 Telegram 账号（登录/退出/查看列表）"
        echo -e "    ${C}4.${X} 卸载 Bot"
        echo -e "    ${C}q.${X} 退出"
        echo ""
        read -rp "$(echo -e "  ${ASK} 输入选项: ")" choice
        case "$choice" in
            1) do_install ;;
            2) do_add_account ;;
            3)
                source "$VENV_DIR/bin/activate" 2>/dev/null || true
                cd "$BOT_DIR"
                account_menu
                ;;
            4) do_uninstall ; break ;;
            q|Q) break ;;
            *) echo -e "${ERR} 无效选项" ;;
        esac
    done
}

# ── 入口菜单 ──────────────────────────────────────────────────
main() {
    clear
    echo -e "${W}"
    echo "  ████████╗███████╗██╗     ███████╗ ██████╗ ██████╗  █████╗ ███╗   ███╗"
    echo "     ██╔══╝██╔════╝██║     ██╔════╝██╔════╝ ██╔══██╗██╔══██╗████╗ ████║"
    echo "     ██║   █████╗  ██║     █████╗  ██║  ███╗██████╔╝███████║██╔████╔██║"
    echo "     ██║   ██╔══╝  ██║     ██╔══╝  ██║   ██║██╔══██╗██╔══██║██║╚██╔╝██║"
    echo "     ██║   ███████╗███████╗███████╗╚██████╔╝██║  ██║██║  ██║██║ ╚═╝ ██║"
    echo "     ╚═╝   ╚══════╝╚══════╝╚══════╝ ╚═════╝ ╚═╝  ╚═╝╚═╝  ╚═╝╚═╝     ╚═╝"
    echo -e "${X}"
    echo -e "  ${C}Telegram Userbot 管理脚本${X}\n"

    # 判断是否已安装
    if [ -d "$VENV_DIR" ] && [ -f "$BOT_DIR/.env" ]; then
        echo -e "  ${OK} 检测到已安装的 Bot"
        echo ""
        echo -e "  ${W}请选择操作：${X}"
        echo -e "    ${C}1.${X} 管理（重装 / 换号 / 卸载）"
        echo -e "    ${C}2.${X} 重新安装"
        echo -e "    ${C}q.${X} 退出"
        echo ""
        read -rp "$(echo -e "  ${ASK} 输入选项: ")" choice
        case "$choice" in
            1) manage_menu ;;
            2) do_install ;;
            q|Q) exit 0 ;;
            *) echo -e "${ERR} 无效选项" ;;
        esac
    else
        echo -e "  ${INFO} 未检测到安装，开始安装流程..."
        sleep 1
        do_install
    fi
}

main
