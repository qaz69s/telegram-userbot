# Telegram Userbot

基于 Telethon 的模块化 Telegram 人形 Bot，支持多账号、插件系统。

## 一键安装

Debian / Ubuntu / RHEL / Arch 等（有 bash）：

```bash
bash <(curl -fsSL https://raw.githubusercontent.com/qaz69s/telegram-userbot/main/install.sh)
```

Alpine Linux（默认只有 ash，不含 bash/sudo/git）：

```sh
wget -qO- https://raw.githubusercontent.com/qaz69s/telegram-userbot/main/install.sh | sh
```

或手动操作（任何发行版）：

```bash
apk add git bash        # Alpine 先装这两个；Debian 系可跳过
git clone https://github.com/qaz69s/telegram-userbot.git
cd telegram-userbot
bash setup.sh
```

安装流程：检查环境 → 创建虚拟环境 → 装依赖 → 登录 Telegram → 启动服务

## 发行版适配

安装脚本自动识别环境，无需手改：

- **包管理器**：`apk`(Alpine) / `apt-get`(Debian,Ubuntu) / `dnf`,`yum`(RHEL 系) / `pacman`(Arch) / `zypper`(SUSE)
- **服务管理**：`systemd` 或 `OpenRC`（Alpine），安装时自动生成对应服务文件
- **C 运行库**：glibc / musl 自动识别，musl 下缺预编译轮子时自动装编译依赖重试
- **插件依赖**：`#gif` 缺 ffmpeg、`#speedtest` 缺 Ookla CLI 时，都按本机包管理器自动安装

Alpine 注意事项：

| 项目 | 说明 |
|------|------|
| bash | 默认没有，`apk add bash`（`install.sh` 会自动装） |
| 服务管理 | Alpine 用 OpenRC：`rc-service telegram-userbot {start,stop,restart,status}`、日志在 `data/service.log` |
| root 权限 | 以 root 运行 `bash setup.sh`（或 `su -c 'bash setup.sh'`），Alpine 默认无 sudo |
| cryptg | 官方无 musllinux 轮子（需要 Rust 编译）。装不上不影响功能，Telethon 自动退回纯 Python 加密；想提速可 `apk add rust cargo openssl-dev` 后 `pip install cryptg` |
| 编码 | 服务文件已注入 `PYTHONUTF8=1`，避免 musl 无 locale 导致中文输出异常 |

## 命令

默认命令前缀 `#`，所有命令**在任意聊天窗口发送**即可（userbot 模式）。

| 命令 | 说明 |
|------|------|
| `#help` | 列出所有已安装插件 |
| `#dc` | 测试到 Telegram DC1~DC5 的延迟 |
| `#ai <prompt>` | AI 对话 |
| `#reboot` | 重启 Bot 服务 |
| `#ph [on\|off\|now\|a\|b\|c]` | 整点自动换头像；a=十二时辰(2h) b=随机光晕(1h) c=液态玻璃泡泡(1h) |

更多命令由各插件提供，见 `plugins/` 目录。

## 插件

插件放在 `plugins/` 目录下，继承 `BasePlugin` 即可。内置插件：

- `help.py` — 帮助列表
- `dc.py` — 数据中心延迟测试
- `ai.py` — AI 对话
- `reboot.py` — 重启 Bot
- `del.py` — 消息管理
- 等等

## 结构

```
telegram-userbot/
├── main.py                 # 入口（修复: connect 超时保护 + session 自动清理）
├── setup.sh                # 安装脚本
├── install.sh              # 一键安装入口
├── core/
│   ├── __init__.py
│   ├── database.py         # SQLite 数据库
│   ├── plugin_manager.py   # 插件管理器
│   ├── plugin_base.py      # 插件基类
│   └── sysenv.py           # 跨发行版适配层（包管理/服务管理/libc）
├── plugins/                # 插件目录
├── scripts/
│   ├── auth.py             # 账号登录管理
│   └── setup_reboot_sudo.sh
├── .env.example
├── requirements.txt
└── README.md
```

## 卸载

```bash
cd telegram-userbot && bash setup.sh
# 选管理 → 卸载
```

或手动（systemd）：

```bash
systemctl stop telegram-userbot
systemctl disable telegram-userbot
rm -rf /root/telegram-bot
```

或手动（Alpine / OpenRC）：

```bash
rc-service telegram-userbot stop
rc-update del telegram-userbot default
rm -f /etc/init.d/telegram-userbot
rm -rf /root/telegram-userbot
```
