<div align="center">

<img src="web/static/icons/antigravity.png" alt="Antigravity" width="36" height="36" />&nbsp;<img src="web/static/icons/claude.png" alt="Claude Code" width="36" height="36" />&nbsp;<img src="web/static/icons/codex.png" alt="Codex" width="36" height="36" />&nbsp;<img src="web/static/icons/deepseek.png" alt="DeepSeek Harness" width="36" height="36" />&nbsp;<img src="web/static/icons/hermes.png" alt="Hermes Agent" width="36" height="36" />&nbsp;<img src="web/static/icons/kimi.png" alt="Kimi Code" width="36" height="36" />&nbsp;<img src="web/static/icons/minimax.png" alt="MiniMax Code" width="36" height="36" />&nbsp;<img src="web/static/icons/mimo.png" alt="Xiaomi MiMo" width="36" height="36" />&nbsp;<img src="web/static/icons/opencode.png" alt="OpenCode" width="36" height="36" />&nbsp;<img src="web/static/icons/workbuddy.png" alt="WorkBuddy" width="36" height="36" />

# Agent Remote Control

**零第三方后端依赖、单进程十合一统一多 Agent 移动端 PWA 远程工作台**

*Zero-dependency, single-gateway, Agent-native unified web & mobile PWA control plane for Antigravity, Claude Code, Codex, DeepSeek Harness, Hermes, Kimi Code, MiniMax Code, Xiaomi MiMo, OpenCode, and WorkBuddy.*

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
> **零公网端口暴露原则**：网关默认严格绑定 `127.0.0.1:9300`，绝不直接暴露到局域网或公网；远程访问通过 **Tailscale Serve**（WireGuard 端到端加密内网 HTTPS 反代）实现安全闭环，支持本地独立 HMAC Cookie 鉴权或可选 Tailscale 身份白名单免密直登（`ARC2_TRUST_TAILSCALE_USER`），并附带严格的跨站 POST CSRF 校验。

## AI 助手一键自动部署（推荐）

本项目内置 **`AGENT_SETUP.md`** 自动化协议与确定性总控命令行 **`ctl.py`**（`doctor` / `onboard` / `verify` / `credentials`）。无需手动编辑 `.env` 或源码——把下面提示词发给任意 AI Coding Agent（Claude Code、Codex、Cursor、Antigravity、Hermes 等）即可完成环境检测、配置与验收。

### 情况 A：你已经获取了项目目录

在项目目录下打开你的 AI 助手，发送：

```text
请阅读当前目录下的 AGENT_SETUP.md，先运行环境体检告诉我电脑上哪些 AI Agent 已经就绪、还缺什么前置条件；等我确认要开启的 Agent 以及登录方式（仅密码登录，或开启 Tailscale 当前账号免密直登）后，帮我完成一键配置、Tailscale 远程打通、服务启动与验收，最后把访问链接和登录凭据/免密状态发给我。
```

### 情况 B：从仓库地址从头部署

把下面提示词直接发给 AI 助手，即可全自动克隆并部署：

```text
帮我部署这个项目：https://github.com/Luofeng-Cloud/Agent-Remote-Control.git 。请先克隆仓库到本地合适目录，然后严格按照项目里的 AGENT_SETUP.md 帮我检测环境、确认要启用的 Agent 与登录方式（密码或 Tailscale 免密直登）并完成一键配置与验收，最后给我访问链接和登录凭据/免密状态。
```

---

## 核心能力与适配矩阵

ARC 将 10 套本地 Agent 整合进**单个 Python 标准库 HTTP/SSE 网关（`gateway.py`）与统一浅色/深色响应式 React SPA**：

| 适配器 | 数据与历史会话来源 | 实时执行与交互 | 能力支持 |
| :--- | :--- | :--- | :--- |
| **Antigravity (`adapters/antigravity.py`)** | 读取 `~/.gemini/antigravity/conversation_summaries.db` + `transcript.jsonl` / `transcript_full.jsonl`（长回复防截断） | 优先常驻复用 `agy acp --stdio`（支持 `ARC2_AGY_FORCE_CLI=1` 回退单次 `agy` CLI） | 自动检测登录态、官方多模型（含模型内置推理档位）、重命名/置顶/归档、文件/图片上传 |
| **Claude Code (`adapters/claude.py`)** | 扫描 `~/.claude/projects/**/*.jsonl` | 调用 `claude -p --output-format stream-json` | 自动检测登录态、同步 `settings.json` 模型、权限/推理切换、文件/图片上传、对话原地撤回/可选文件还原 |
| **Codex (`adapters/codex.py`)** | 读取 `~/.codex/state_5.sqlite` + Rollout `.jsonl` | 调用 `codex exec --json -` 增量解析 | 自动检测登录态、同步 `models_cache.json`/`config.toml` 模型与推理档位、文件/图片上传、对话原地撤回/可选文件还原 |
| **DeepSeek Harness (`adapters/deepseek.py`)** | 读取 `~/.dsh` v4 JSONL（zstd 压缩） | 调用 `dsh` CLI 无头模式 | 自动检测登录态、同步 `cordis.patch.yml` 与历史保存模型、工作区管理、重命名/置顶/归档、对话原地撤回（非压缩 JSONL）/可选文件还原 |
| **Hermes (`adapters/hermes.py`)** | 只读读取 Hermes `state.db` | 调用 `hermes chat -q --resume` 异步作业流 | 多模型/推理强度、会话重命名、桌面偏好同步、文件/图片上传与会话内文件预览、对话原地撤回/可选文件还原 |
| **Kimi Code (`adapters/kimi.py`)** | 扫描 `~/.kimi-code/sessions/` 与 `~/.kimi/sessions/`（`state.json` + `wire.jsonl` / `context.jsonl`） | 调用 `kimi -p --output-format stream-json` | 自动检测登录态、同步 `config.toml`/缓存模型、权限切换、重命名/置顶/归档、对话原地撤回/可选文件还原 |
| **MiniMax Code (`adapters/minimax.py`)** | 读取 `~/.minimax/v2/sqlite/runtime-state.sqlite` | 调用 `mcode` CLI | 自动检测登录态、本地配置多模型/推理切换、重命名/置顶/归档、文件上传 |
| **Xiaomi MiMo (`adapters/mimo.py`)** | MiMo Desktop 本地 API（`/v2/models` 动态拉取）+ `mimocode.jsonc` / `mimocode.db` 回退 | 实时代理桌面端会话流（支持离线回退） | 跨平台桌面数据目录、工作区管理、动态多模型/推理切换 |
| **OpenCode (`adapters/opencode.py`)** | 读取 OpenCode SQLite 数据库 | 优先接入 OpenCode HTTP v2 共享服务（自动按需拉起，支持回退 `opencode` CLI） | 自动检测可用模型并同步 `opencode.json`/`opencode.jsonc` 与 `opencode models`、工作区管理、重命名/置顶/归档、文件上传 |
| **WorkBuddy (`adapters/workbuddy.py`)** | 读取 `~/.workbuddy/workbuddy.db` + 会话 JSONL | 调用 `codebuddy` / WorkBuddy 无头 CLI | 自动检测登录态、多模型/推理切换、重命名/置顶/归档、文件上传、对话原地撤回/可选文件还原 |

> [!NOTE]
> **动态模型发现与 Antigravity 模型边界**：全部 10 个适配器均会动态探测本地已配置或新增的模型；若当前会话使用不在可选目录中的自定义模型，输入框下拉会以「当前会话模型」分组准确回显。需要注意：**Antigravity** 远程端通过官方 `agy acp --stdio`（及 `agy` CLI 回退）执行，仅支持官方模型（推理强度档位已内置于模型 ID）；若桌面端通过第三方补丁接入了自定义模型，历史消息仍会完整同步并显示在「当前会话模型」中，但无法经官方 `agy` 通道直接发送。
>
> **对话回退、文件快照与重新生成边界**：
> - **原生原地撤回（`capabilities.rewind: true`）**：**Claude Code / Hermes / Codex / Kimi Code / WorkBuddy / DeepSeek Harness（非压缩 JSONL）** 6 个本地可截断适配器支持真·原地历史截断与原文编辑重发；
> - **10/10 全覆盖安全分支回退与零污染文件快照（`capabilities.fork_rewind` & `file_checkpoint`）**：**Antigravity / OpenCode / MiMo / MiniMax** 4 个外部存储适配器及 DeepSeek `.zstd` 压缩归档自动切换为「安全分支回退」（完整保留原会话数据库，携带前文上下文开启干净新分支）；全部 10 个适配器均支持 AI 回复一键「重新生成」，以及独立裸仓零污染工作区文件快照（工作区「快照」页签支持差异预览、仅还原文件而不破坏对话）。

### 核心特性

- **一码双模式（Multi / Single）**：
  - **Multi 模式（默认）**：`ARC2_ENABLED_AGENTS=auto` 时单实例加载全部 10 个适配器，并在侧栏自动标注就绪状态（未安装 / 未登录的 Agent 自动置灰提示，完成安装或登录后点开切换框自动激活并同步模型；亦可通过 `ARC2_ENABLED_AGENTS` 设为逗号列表精确筛选），支持侧栏切换、命令面板（`Ctrl/Cmd+K`）与统一登录。
  - **Single 模式**：通过 `--mode single --agent <antigravity|claude|codex|deepseek|hermes|kimi|minimax|mimo|opencode|workbuddy> --port <端口>` 启动单 Agent 独立实例，使用独立 PID/日志与动态专属 PWA Manifest 与图标。
- **双向免刷新实时同步与工作区抽屉**：
  - 全部 10 个适配器提供 `<3ms` 只读指纹检测（覆盖 SQLite `.db/.db-wal/.db-shm` 与 JSONL 变更）：在本地 IDE/CLI 聊天时，远程网页 1–2 秒内自动增量刷新会话与消息，无需手动刷新；Antigravity 检测到本地端运行时会显示「本地端运行中...」且不锁死远程输入框；
  - 线程安全 `EventBus` 驱动全局运行态与会话内逐字流式输出；前端监听 `visibilitychange`、`pageshow`、`focus` 与 `online`，切回前台自动静默校准（带去重防抖与滚动位置保护），顶部状态栏提供 SSE 断线/离线提示与一键重连、任务完成/报错提醒开关（Web Audio 提示音 + 震动 + 后台系统通知 + 标签页 `✓`/`✕` 标识）、实时耗时计时器与当前调用工具名展示；
  - 右侧工作区抽屉集成 Git 改动汇总与 Unified Diff 着色、工作区文件树与检索、文件检查点（快照差异预览与仅还原文件）、代码/Markdown/文档全格式预览（含 `file:///` 与 `#L` 行号锚点一键预览、GB18030/GBK 中文文件回退、浅/深色模式统一暗底代码预览高亮）及 `Ctrl/Cmd+K` 全键盘导航。
- **全平台原生级响应式适配（Windows / macOS / Linux / iOS / iPadOS / Android）**：
  - **宿主机（被控端）**：支持 Windows 无窗口后台拉起及 POSIX `start_new_session` 进程组脱离，自动探测 Windows / macOS App / Homebrew / Linux 下的 Tailscale 与各 Agent 路径；
  - **移动端与平板（控制端）**：960px 以下自动切换抽屉布局并集成 `visualViewport` 软键盘高度跟踪；iOS 主屏 PWA 自动注入 `apple-touch-icon` 与顶/底 `env(safe-area-inset-*)` 刘海/灵动岛安全区；纯触屏平板（`@media (hover: none) and (pointer: coarse)`）常显操作按钮且支持 `Enter` 换行、`Cmd/Ctrl+Enter` 快捷发送，同时对桌面端及触控笔记本零干扰。
- **Antigravity 同款对话控制与可选文件回滚**：
  - 网关级待发消息队列（`shared/queue.py`）：运行中直接打字自动切换「加入待发队列」（单会话 FIFO 上限 20 条，支持暂停/继续、清空、置顶/插队即时发送、撤回编辑、移出；上一轮出错或手动停止自动暂停）；
  - 停止后弹出轻提示，一键「撤回原文到输入框」；支持按会话隔离的 `localStorage` 草稿持久化、图片附件缩略图、错误条一键重试与标题栏运行/后台完成状态前缀（`●` / `✓`）；
  - 历史用户消息支持复制与「填回输入框编辑」，AI 回复支持一键「重新生成」；对 6 个可本地截断的 Agent（含 DeepSeek 非压缩 JSONL）提供真·原地对话撤回（`shared/rewind.py`），对 4 个外部存储适配器及压缩归档提供「保留原会话 + 携带前文上下文开启干净分支」安全回退；全部 10 个适配器均配套零污染影子 Git 文件快照还原（`shared/checkpoints.py`，独立裸仓 `data/checkpoints/`，不污染原目录与 `.git`，支持弹窗内可选还原或工作区「快照」页签单独还原）。
- **双重安全鉴权与本地配置隔离**：
  - 首次部署或未配置时，自动生成 32 字节随机 HMAC 签名密钥（`ARC2_WEB_SECRET`）写入本地 `.env`；Web 登录默认账号密码为 `admin` / `123456`（支持通过 `--password`、`ARC2_WEB_PASSWORD` 或 `scrypt` 哈希 `ARC2_WEB_PASSWORD_HASH` 自定义）；
  - 可选配置 `ARC2_TRUST_TAILSCALE_USER`（由 `ctl.py onboard --trust-tailscale-self` 一步开启）信任指定 Tailscale 账号经 Tailscale Serve HTTPS 免密直登，同时所有写操作附带严格 POST `Origin`/`Sec-Fetch-Site` 跨站 CSRF 校验。

---

## 系统架构与工程原理

```mermaid
flowchart TD
    Mobile["移动端 PWA / 桌面浏览器"] -->|"Tailscale HTTPS"| TS["Tailscale Serve (/ 或自定义路径)"]
    TS -->|"127.0.0.1:9300"| GW["gateway.py (纯标准库 ThreadingHTTPServer)"]
    CTL["ctl.py (doctor / onboard / verify / credentials)"] -.->|"配置 .env & 生命周期"| GW
    GW --> AUTH["shared/auth.py (HMAC Cookie + Tailscale 免密 + CSRF)"]
    GW --> SSE["shared/events.py & shared/git_diff.py (SSE + 实时指纹同步 + Diff)"]
    GW --> FILES["shared/files.py (Range 分片 / 上传 / 工作区树)"]
    GW --> CTRL["shared/queue.py & shared/checkpoints.py & shared/rewind.py (待发队列 / 影子快照 / 撤回备份)"]
    GW --> AD["adapters/ (10 个 Agent 适配器)"]
    GW --> WEB["web/dist/ & web/static/ (预构建产物 + 唯一共享静态资源)"]
```

- **纯标准库 HTTP/SSE 网关（`gateway.py`）**：基于 `ThreadingHTTPServer` 与内存级线程安全 `EventBus`（`shared/events.py`）实现零第三方依赖部署；通过 `X-Forwarded-Proto` 自动识别 Tailscale HTTPS 并下发 `HttpOnly; SameSite=Lax; Secure` 签名 Cookie。
- **确定性鉴权与路径防火墙（`shared/auth.py`, `shared/paths.py`）**：支持明文密码自动迁移/校验与 `scrypt` 哈希校验，内置基于客户端 IP 的登录防爆破限流，并支持通过 `ARC2_TRUST_TAILSCALE_USER` 在 Tailscale Serve HTTPS 入口免密直登（写请求强制 POST `Origin`/`Sec-Fetch-Site` CSRF 校验）；文件浏览与上传严格隔离 OS 系统目录、`.ssh`/`.aws`/`.gnupg`/`.kube` 及 `.env`、各 Agent SQLite 数据库等敏感文件；`.html`/`.htm`/`.svg` 强制以附件方式下载并附加 `CSP: sandbox`。
- **适配器隔离与进程树控制（`adapters/`, `shared/proc.py`）**：每个 Agent 的历史解析、并发队列（`MAX_JOBS`）、CLI 异步流转换、只读指纹检测与中断清理（Windows `taskkill /F /T` / POSIX `os.killpg`）各自独立，互不阻塞。

### 统一共享层与分 Agent 差异边界

为确保 10 个 Agent 在视觉、交互与核心控制能力上一致，架构严格划分为「一套共享层 + 薄适配器层」：

| 维度 | 作用范围 | 涉及模块与说明 |
| :--- | :--- | :--- |
| **视觉主题与配色系统** | 10 个 Agent 共用 | `frontend/src/styles/tokens.css`、`global.css`、`lib/theme.ts`：暖纸浅色 / 石墨深色双主题、统一炭黑/米白单色主强调（不再随 Agent 变色）、白卡选中会话、弹窗阴影与中屏/移动端响应式布局 |
| **页面外壳、路由与动态标识** | 10 个 Agent 共用 | `frontend/index.html`、`App.tsx`、`LoginView.tsx`、`gateway.py`：`?agent=&session=` 刷新持久化、未知路径 302 重定向、标签页状态前缀（`●`/`✓`）与动态 `favicon` / `apple-touch-icon`（默认/登录页统一 Antigravity 图标）、HMAC Cookie + CSRF |
| **输入框与对话控制引擎** | 10 个 Agent 共用 | `components/Composer.tsx`、`MessageStream.tsx`、`shared/queue.py`：网关级 FIFO 待发队列（每会话上限 20 条，出错/手动停止自动暂停）、运行中打字入队、停止后轻提示一键填回原文、按会话隔离草稿、历史消息复制与填回编辑、图片缩略图、一键重试条、长模型名省略与重名目录消歧 |
| **工作区抽屉与快捷面板** | 10 个 Agent 共用 | `components/WorkspaceDrawer.tsx`、`CommandPalette.tsx`、`Sidebar.tsx`、`shared/files.py`、`shared/git_diff.py`：Git Diff 着色与一键预览、文件树检索与预览缓存、Markdown 代码高亮与复制、`Ctrl/Cmd+K` 命令面板与快捷键鉴权守卫、侧栏底部菜单自动上翻 |
| **撤回与文件快照公共底座** | 共享底座 + 能力开关 | `shared/rewind.py`、`shared/checkpoints.py`、`components/RewindDialog.tsx`：原子截断备份（`data/rewind_backups/`）、独立裸仓影子 Git 快照（`data/checkpoints/`，零污染原目录与 `.git`，默认不勾选还原文件） |
| **原生适配器边界** | 各 `adapters/<id>.py` 独立 | 各自的历史会话存储读取、CLI 无头调用参数、模型/推理强度与权限目录、登录/就绪状态检测，以及专属图标 `web/static/icons/<id>.png` |
| **对话原地撤回能力** | 6 原生 / 4 分支（10/10 全覆盖） | `capabilities.rewind`：Claude Code / Hermes / Codex / Kimi Code / WorkBuddy / DeepSeek（非压缩 JSONL）6 个支持原生原地截断；Antigravity / OpenCode / MiMo / MiniMax 4 个（及 DeepSeek 压缩归档）自动走安全分支回退（保留原会话并携带上下文开启新分支）；全部 10 个默认支持 `file_checkpoint` 与 `fork_rewind` |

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
├── adapters/                 # 10 个 Agent 适配器（antigravity / claude / codex / deepseek / hermes / kimi / minimax / mimo / opencode / workbuddy）
├── shared/                   # 鉴权（auth.py）、SSE（events.py）、Diff（git_diff.py）、文件服务（files.py）、路径安全（paths.py）、进程工具（proc.py）、待发队列（queue.py）、影子快照（checkpoints.py）、撤回备份（rewind.py）
├── tests/                    # 纯标准库 unittest 核心回归测试套件（鉴权/CSRF、路径安全、队列/事件、影子快照、适配器）
├── frontend/                 # React 19 + Vite + TypeScript 前端源码
├── web/static/               # 唯一共享静态资源（10 个 Agent 图标、vendor/、PWA 图标与 sw.js）
└── web/dist/                 # 前端生产构建产物（index.html 与 assets/，由 gateway.py 托管）
```

---

## 快速开始与配置

### 1. 环境依赖

- **宿主机**：Windows 10/11、macOS 或 Linux，**Python 3.10+**（后端零第三方依赖）。
- **本地 Agent**：至少安装并初始化过 `Antigravity`、`Claude Code`、`Codex`、`DeepSeek Harness`、`Hermes`、`Kimi Code`、`MiniMax Code`、`Xiaomi MiMo Desktop`、`OpenCode`、`WorkBuddy` 中的任意一个。
- **远程访问（可选）**：安装并登录 [Tailscale](https://tailscale.com/) 客户端（若仅限本机浏览器访问，可追加 `--local-only`）。

### 2. 配置初始化与命令行运行

> [!TIP]
> 运行 `ctl.py onboard` 会自动生成本地 `.env`（默认账号密码 `admin` / `123456`，可追加 `--password "<密码>"` 自定义，并自动生成 32 字节随机 HMAC 密钥），无需手动填写密钥；如需精细定制，可先复制 `.env.example` 为 `.env`。

<details>
<summary>展开查看常用环境变量说明（.env.example）</summary>

| 变量名 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `ARC2_HOST` / `ARC2_PORT` | `127.0.0.1` / `9300` | 本地监听地址与端口（默认仅绑定本机回环） |
| `ARC2_MODE` / `ARC2_AGENT` | `multi` / 空 | `multi` 多 Agent 合一或 `single` 单 Agent 独立实例 |
| `ARC2_ENABLED_AGENTS` | `auto` | `auto`/`all` 或逗号分隔启用列表（如 `claude,codex`） |
| `ARC2_TAILSCALE_HOST` / `ARC2_SERVE_PATH` | 自动探测 / `/` | Tailscale 机器域名与反向代理挂载路径 |
| `ARC2_WEB_USER` / `ARC2_WEB_PASSWORD` | `admin` / `123456` | Web 登录账号与密码（支持 `ARC2_WEB_PASSWORD_HASH`） |
| `ARC2_TRUST_TAILSCALE_USER` | 空 | 可选：允许经 Tailscale Serve HTTPS 免密直登的 Tailscale 账号邮箱（逗号分隔） |
| `DEFAULT_CWD` / `EXTRA_ALLOWED_ROOTS` | 空 | 默认新建会话工作目录与额外允许浏览/下载的根目录 |
| `*_BIN` / `*_HOME` / `MIMO_DESKTOP_DATA_DIR` | 自动探测 | 自定义各 Agent CLI 路径、配置目录或桌面端数据目录 |

</details>

```bash
# 若系统无 python 命令（常见于 macOS/Linux），将下文 python 替换为 python3 即可

# 1. 环境体检（只读 JSON / 终端摘要）
python -X utf8 ctl.py doctor --json

# 2. 一键部署全部或指定 Agent（初始化 .env、启动网关并绑定 Tailscale；可加 --password "<密码>" 自定义密码）
python -X utf8 ctl.py onboard --agents auto --json
python -X utf8 ctl.py onboard --agents claude,codex --trust-tailscale-self --json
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

Windows 用户可直接双击 [`启动总控.bat`](./启动总控.bat) 使用中文交互式菜单完成启动、自检、部署与凭据状态查看。

---

## 贡献指南与开源协议

- 欢迎通过 GitHub Issues 提交缺陷反馈与新 Agent 适配器建议，或 Fork 本仓库后提交 Pull Request（提交前请确保 `frontend` 构建通过且不含任何本地 `.env`/密钥残留）。
- 本项目基于 **[Apache License 2.0](./LICENSE)** 协议开源。
