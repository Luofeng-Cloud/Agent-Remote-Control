<div align="center">

<img src="frontend/public/icons/hermes.png" alt="Hermes Agent" width="44" height="44" />&nbsp;&nbsp;<img src="frontend/public/icons/mimo.png" alt="Xiaomi MiMo" width="44" height="44" />&nbsp;&nbsp;<img src="frontend/public/icons/claude.png" alt="Claude Code" width="44" height="44" />&nbsp;&nbsp;<img src="frontend/public/icons/codex.png" alt="Codex" width="44" height="44" />&nbsp;&nbsp;<img src="frontend/public/icons/kimi.png" alt="Kimi Code" width="44" height="44" />

# Agent Remote Control

**零第三方后端依赖、单进程五合一统一多 Agent 移动端 PWA 远程工作台**

*Zero-dependency, single-gateway, Agent-native unified web & mobile PWA control plane for Hermes, Xiaomi MiMo, Claude Code, Codex, and Kimi Code.*

[![License](https://img.shields.io/badge/License-Apache_2.0-blue.svg?style=flat-square)](./LICENSE)
[![Python](https://img.shields.io/badge/Python-3.10+-3776AB?style=flat-square&logo=python&logoColor=white)](https://www.python.org/)
[![Dependencies](https://img.shields.io/badge/Backend-Stdlib_Only-10B981?style=flat-square)](https://docs.python.org/3/library/)
[![Frontend](https://img.shields.io/badge/Frontend-React_19_+_Vite-61DAFB?style=flat-square&logo=react&logoColor=black)](https://react.dev/)
[![Tunnel](https://img.shields.io/badge/Tunnel-Tailscale_Serve-0F172A?style=flat-square&logo=tailscale&logoColor=white)](https://tailscale.com/)
[![Platform](https://img.shields.io/badge/Platform-Windows_|_macOS_|_Linux_|_iOS_|_Android-64748B?style=flat-square)](#核心能力与适配矩阵)
[![PWA](https://img.shields.io/badge/PWA-Installable-5B8CFF?style=flat-square&logo=pwa&logoColor=white)](https://web.dev/progressive-web-apps/)

[AI 助手一键部署](#ai-助手一键自动部署推荐) · [核心能力与适配矩阵](#核心能力与适配矩阵) · [系统架构](#系统架构与工程原理) · [目录结构](#源码目录结构) · [快速开始与配置](#快速开始与配置) · [贡献与协议](#贡献指南与开源协议)

</div>

---

> [!IMPORTANT]
> **零公网端口暴露原则**：网关默认严格绑定 `127.0.0.1:9300`，绝不直接暴露到局域网或公网；远程访问通过 **Tailscale Serve**（WireGuard 端到端加密内网 HTTPS 反代）与本地独立签名 Cookie 鉴权实现安全闭环。

## AI 助手一键自动部署（推荐）

本项目内置 **`AGENT_SETUP.md`** 自动化协议与确定性总控命令行 **`ctl.py`**（`doctor` / `onboard` / `verify` / `credentials`）。无需手动编辑 `.env` 或源码——把下面提示词发给任意 AI Coding Agent（Claude Code、Codex、Cursor、Antigravity、Hermes 等）即可完成环境检测、配置与验收。

### 情况 A：你已经获取了项目目录

在项目目录下打开你的 AI 助手，发送：

```text
请阅读当前目录下的 AGENT_SETUP.md，先运行环境体检告诉我电脑上哪些 AI Agent 已经就绪、还缺什么前置条件；等我确认要开启的 Agent 后，帮我完成一键配置、Tailscale 远程打通、服务启动与验收，最后把访问链接和登录密码发给我。
```

### 情况 B：从仓库地址从头部署

把下面提示词直接发给 AI 助手，即可全自动克隆并部署：

```text
帮我部署这个项目：https://github.com/Luofeng-Cloud/Agent-Remote-Control.git 。请先克隆仓库到本地合适目录，然后严格按照项目里的 AGENT_SETUP.md 帮我检测环境、确认要启用的 Agent 并完成一键配置与验收，最后给我访问链接和登录凭据。
```

---

## 核心能力与适配矩阵

ARC 将多套本地 Agent 整合进**单个 Python 标准库 HTTP/SSE 网关（`gateway.py`）与统一浅色/深色响应式 React SPA**：

| 适配器 | 数据与历史会话来源 | 实时执行与交互 | 能力支持 |
| :--- | :--- | :--- | :--- |
| **Hermes (`adapters/hermes.py`)** | 只读读取 Hermes `state.db` | 调用 `hermes chat -q --resume` 异步作业流 | 多模型/推理强度、会话重命名、桌面偏好同步、文件工作区 |
| **Xiaomi MiMo (`adapters/mimo.py`)** | MiMo Desktop 本地 API + `mimocode.db` 回退 | 实时代理桌面端会话流（支持离线回退） | 跨平台桌面数据目录、工作区管理、多模型/推理切换 |
| **Claude Code (`adapters/claude.py`)** | 扫描 `~/.claude/projects/**/*.jsonl` | 调用 `claude -p --output-format stream-json` | 自动检测登录态、同步 `settings.json` 模型、权限/推理切换、文件/图片上传 |
| **Codex (`adapters/codex.py`)** | 读取 `~/.codex/state_5.sqlite` + Rollout `.jsonl` | 调用 `codex exec --json -` 增量解析 | 自动检测登录态、同步 `models_cache.json`/`config.toml` 模型与推理档位、文件/图片上传 |
| **Kimi Code (`adapters/kimi.py`)** | 扫描 `~/.kimi-code/sessions/` 与 `~/.kimi/sessions/`（`state.json` + `wire.jsonl` / `context.jsonl`） | 调用 `kimi -p --output-format stream-json` | 自动检测登录态、同步 `config.toml`/缓存模型、权限切换、重命名/置顶/归档 |

### 核心特性

- **一码双模式（Multi / Single）**：
  - **Multi 模式（默认）**：单实例加载全部适配器，并在侧栏自动标注就绪状态（未安装 / 未登录的 Agent 自动置灰提示，完成安装或登录后点开切换框自动激活并同步模型；亦可通过 `ARC2_ENABLED_AGENTS` 设为逗号列表精确筛选），支持侧栏切换、命令面板（`Ctrl/Cmd+K`）与统一登录。
  - **Single 模式**：通过 `--mode single --agent <hermes|mimo|claude|codex|kimi> --port <端口>` 启动单 Agent 独立实例，使用独立 PID/日志与动态专属 PWA Manifest 与图标。
- **SSE 实时推流与工作区抽屉**：
  - 线程安全 `EventBus` 驱动全局运行态与会话内逐字流式输出；前端监听 `visibilitychange`、`pageshow` 与 `online`，从手机后台切回前台且连接已断开时自动重置退避并立即重连，不打断正常在线连接；
  - 右侧工作区抽屉集成 Git 改动汇总与 Unified Diff 着色、工作区文件树与检索、代码/Markdown/文档全格式预览。
- **全平台原生级响应式适配（Windows / macOS / Linux / iOS / iPadOS / Android）**：
  - **宿主机（被控端）**：支持 Windows 无窗口后台拉起及 POSIX `start_new_session` 进程组脱离，自动探测 Windows / macOS App / Homebrew / Linux 下的 Tailscale 与各 Agent 路径；
  - **移动端与平板（控制端）**：960px 以下自动切换抽屉布局并集成 `visualViewport` 软键盘高度跟踪；iOS 主屏 PWA 自动注入 `apple-touch-icon` 与顶/底 `env(safe-area-inset-*)` 刘海/灵动岛安全区；纯触屏平板（`@media (hover: none) and (pointer: coarse)`）常显操作按钮且支持 `Enter` 换行、`Cmd/Ctrl+Enter` 快捷发送，同时对桌面端及触控笔记本零干扰。
- **零默认弱密码**：首次部署或未配置密码时，自动生成 16 位强随机密码与 32 字节 HMAC 密钥写入本地 `.env`。

---

## 系统架构与工程原理

```mermaid
flowchart TD
    Mobile["移动端 PWA / 桌面浏览器"] -->|"Tailscale HTTPS"| TS["Tailscale Serve (/ 或自定义路径)"]
    TS -->|"127.0.0.1:9300"| GW["gateway.py (纯标准库 ThreadingHTTPServer)"]
    CTL["ctl.py (doctor / onboard / verify / credentials)"] -.->|"配置 .env & 生命周期"| GW
    GW --> AUTH["shared/auth.py (HMAC Cookie + 防爆破限流)"]
    GW --> SSE["shared/events.py & shared/git_diff.py (SSE + Diff)"]
    GW --> FILES["shared/files.py (Range 分片 / 上传 / 工作区树)"]
    GW --> AD["adapters/ (hermes / mimo / claude / codex / kimi)"]
    GW --> WEB["web/dist/ (React 19 + Vite 预构建产物)"]
```

- **纯标准库 HTTP/SSE 网关（`gateway.py`）**：基于 `ThreadingHTTPServer` 与内存级线程安全 `EventBus`（`shared/events.py`）实现零第三方依赖部署；通过 `X-Forwarded-Proto` 自动识别 Tailscale HTTPS 并下发 `HttpOnly; SameSite=Lax; Secure` 签名 Cookie。
- **确定性鉴权与路径防火墙（`shared/auth.py`, `shared/paths.py`）**：支持明文密码自动迁移/校验与 `scrypt` 哈希校验，内置基于客户端 IP 的登录防爆破限流；文件浏览与上传严格隔离 OS 系统目录、`.ssh`/`.aws`/`.gnupg`/`.kube` 及 `.env`、`state.db` 等敏感文件。
- **适配器隔离与进程树控制（`adapters/`, `shared/proc.py`）**：每个 Agent 的历史解析、并发队列（`MAX_JOBS`）、CLI 异步流转换与中断清理（Windows `taskkill /F /T` / POSIX `os.killpg`）各自独立，互不阻塞。

---

## 源码目录结构

```text
agent-remote-control/
├── AGENT_SETUP.md            # AI 助手 3 步自动化部署协议
├── AGENTS.md / CLAUDE.md     # Agent 工具自动入口指引
├── LICENSE                   # Apache-2.0 开源协议
├── ctl.py                    # 统一控制面 CLI（doctor / onboard / verify / start / status / credentials）
├── gateway.py                # ARC 统一 Web、SSE 与 API 网关（纯标准库）
├── 启动总控.bat              # Windows 中文交互式总控台
├── .env.example              # 环境变量配置模板
├── adapters/                 # Hermes / Xiaomi MiMo / Claude / Codex / Kimi 适配器
├── shared/                   # 鉴权（auth.py）、SSE（events.py）、Diff（git_diff.py）、文件服务（files.py）、进程工具（proc.py）
├── frontend/                 # React 19 + Vite + TypeScript 前端源码
└── web/dist/                 # 前端生产构建静态产物（由 gateway.py 直接托管）
```

---

## 快速开始与配置

### 1. 环境依赖

- **宿主机**：Windows 10/11、macOS 或 Linux，**Python 3.10+**（后端零第三方依赖）。
- **本地 Agent**：至少安装并初始化过 `Hermes`、`Xiaomi MiMo Desktop`、`Claude Code`、`Codex`、`Kimi Code` 中的任意一个。
- **远程访问（可选）**：安装并登录 [Tailscale](https://tailscale.com/) 客户端（若仅限本机浏览器访问，可追加 `--local-only`）。

### 2. 配置初始化与命令行运行

> [!TIP]
> 运行 `ctl.py onboard` 会自动生成本地 `.env`（含随机高强度密码与 HMAC 密钥），无需手动填写密钥；如需精细定制，可先复制 `.env.example` 为 `.env`。

<details>
<summary>展开查看常用环境变量说明（.env.example）</summary>

| 变量名 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `ARC2_HOST` / `ARC2_PORT` | `127.0.0.1` / `9300` | 本地监听地址与端口（默认仅绑定本机回环） |
| `ARC2_MODE` / `ARC2_AGENT` | `multi` / 空 | `multi` 多 Agent 合一或 `single` 单 Agent 独立实例 |
| `ARC2_ENABLED_AGENTS` | `auto` | `auto`/`all` 或逗号分隔启用列表（如 `claude,codex`） |
| `ARC2_TAILSCALE_HOST` / `ARC2_SERVE_PATH` | 自动探测 / `/` | Tailscale 机器域名与反向代理挂载路径 |
| `ARC2_WEB_USER` / `ARC2_WEB_PASSWORD` | `admin` / 自动生成 | Web 登录账号与密码（支持 `ARC2_WEB_PASSWORD_HASH`） |
| `DEFAULT_CWD` / `EXTRA_ALLOWED_ROOTS` | 空 | 默认新建会话工作目录与额外允许浏览/下载的根目录 |
| `*_BIN` / `*_HOME` / `MIMO_DESKTOP_DATA_DIR` | 自动探测 | 自定义各 Agent CLI 路径、配置目录或桌面端数据目录 |

</details>

```bash
# 1. 环境体检（只读 JSON / 终端摘要）
python -X utf8 ctl.py doctor --json

# 2. 一键部署全部或指定 Agent（自动生成强密码、启动网关并绑定 Tailscale）
python -X utf8 ctl.py onboard --agents auto --json
python -X utf8 ctl.py onboard --agents claude,codex --json
# 仅本机访问（不配置 Tailscale）：
python -X utf8 ctl.py onboard --agents claude,codex --local-only --json

# 3. 单 Agent 独立实例模式
python -X utf8 ctl.py start --mode single --agent claude --port 9301
python -X utf8 ctl.py status --mode single --agent claude --port 9301
python -X utf8 ctl.py stop --mode single --agent claude

# 4. 日常运维
python -X utf8 ctl.py status --json
python -X utf8 ctl.py credentials --show-password
python -X utf8 ctl.py start
python -X utf8 ctl.py stop
python -X utf8 ctl.py restart
python -X utf8 ctl.py verify --json
python -X utf8 ctl.py repair-tailscale
```

### 3. 前端二次开发

仓库已内置构建好的 `web/dist/`，仅部署运行无需安装 Node.js；如需修改前端界面：

```bash
cd frontend
npm install
npm run build
```

Windows 用户可直接双击 [`启动总控.bat`](./启动总控.bat) 使用中文交互式菜单完成启动、自检、部署与密码查看。

---

## 贡献指南与开源协议

- 欢迎通过 GitHub Issues 提交缺陷反馈与新 Agent 适配器建议，或 Fork 本仓库后提交 Pull Request（提交前请确保 `frontend` 构建通过且不含任何本地 `.env`/密钥残留）。
- 本项目基于 **[Apache License 2.0](./LICENSE)** 协议开源。
