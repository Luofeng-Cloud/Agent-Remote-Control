<div align="center">

<img src="docs/assets/hermes.png" alt="Hermes" width="56" height="56" />&nbsp;&nbsp;<img src="docs/assets/mimo.png" alt="Xiaomi MiMo" width="56" height="56" />&nbsp;&nbsp;<img src="docs/assets/claude.png" alt="Claude Code" width="56" height="56" />&nbsp;&nbsp;<img src="docs/assets/codex.png" alt="Codex" width="56" height="56" />&nbsp;&nbsp;<img src="docs/assets/deepseek.png" alt="DeepSeek Harness" width="56" height="56" />&nbsp;&nbsp;<img src="docs/assets/kimi.png" alt="Kimi Code" width="56" height="56" />

# Agent Remote Control

**零公网暴露、一键开箱的 6 合 1 AI Coding Agent 移动端 PWA 远程控制台套件**

*Zero-exposure, Tailscale-tunneled 6-in-1 mobile PWA & remote web gateway suite for AI Coding Agents.*

[![License](https://img.shields.io/badge/License-Apache_2.0-blue.svg?style=flat-square)](./LICENSE)
[![Python](https://img.shields.io/badge/Python-3.10+-3776AB?style=flat-square&logo=python&logoColor=white)](https://www.python.org/)
[![Dependencies](https://img.shields.io/badge/Gateway_Deps-Stdlib_Only-10B981?style=flat-square)](https://docs.python.org/3/library/)
[![Tunnel](https://img.shields.io/badge/Tunnel-Tailscale_Serve-0F172A?style=flat-square&logo=tailscale&logoColor=white)](https://tailscale.com/)
[![PWA](https://img.shields.io/badge/PWA-Installable-5B8CFF?style=flat-square&logo=pwa&logoColor=white)](https://web.dev/progressive-web-apps/)

[核心矩阵](#核心能力与适配矩阵) · [系统架构](#系统架构与工程原理) · [目录结构](#源码目录结构) · [从源码运行](#从源码运行-run-from-source) · [单 Agent 独立运行](#按需单独运行单个-agent) · [开源协议](#开源协议)

</div>

---

> [!IMPORTANT]
> **零公网端口暴露原则**：全部本地服务与网关严格绑定 `127.0.0.1` 回环地址，绝不直接暴露到局域网或公网；远程访问通过 **Tailscale Serve**（WireGuard 端到端加密内网 HTTPS 反代）与本地独立鉴权体系实现双重安全闭环。

## 核心能力与适配矩阵

本套件采用 **“分形态双路线架构”**：对已有官方本地 Web UI 的 Agent 直接封装进程管理器与守护路由；对无现成远程网页的 Agent 提供纯 Python 标准库编写的轻量 PWA + SSE 网关，并通过 **`shared/static/` 共享 UI 与离线多格式文件预览引擎** 与 **统一总控中心 (`suite_ctl.py` / `suite_watchdog.py`)** 实现按需独立部署或全套一键托管。

| Agent 模块 | 接入形态 | 默认端口 / Tailscale 路径 | 会话历史与执行引擎 | 实时同步机制 |
| :--- | :--- | :--- | :--- | :--- |
| **`hermes-remote-control`** | 自建 PWA + SSE 网关 | `127.0.0.1:9220` → `/app/` | 只读 WAL 打开 `state.db` + `hermes chat -q --resume` | 实时 `/api/sessions/:id/events` SSE 推流 + 增量轮询兜底 |
| **`mimocode-remote-control`** | 自建 PWA + SSE 网关 | `127.0.0.1:9221` → `/mimo/` | 对接小米 MiMo 桌面本地 HTTP API + `mimocode.db` 离线回退 | 实时代理桌面端 `/v1/sessions/:id/events` SSE（含 15s 心跳） |
| **`claude-remote-control`** | 自建 PWA + SSE 网关 | `127.0.0.1:9223` → `/claude/` | 扫描 `~/.claude/projects/**/*.jsonl`（含 mtime 缓存）+ `claude -p` (`stdin`) | `stream-json` 增量 Delta SSE 推流 + 多步工具调用 |
| **`codex-remote-control`** | 自建 PWA + SSE 网关 | `127.0.0.1:9224` → `/codex/` | 读取 `state_5.sqlite` + Rollout `.jsonl` + `codex exec --json -` (`stdin`) | JSONL 事件增量 SSE 推流 + 原生 `codex.exe` 进程树管控 |
| **`deepseek-remote-control`** | 官方 Web 守护封装 | `127.0.0.1:3080` → `/dsh/` | 官方 `@deepseek-ai/dsh` + `@deepseek-ai/dsh-web-app`（Token + 30 天签名 Cookie） | 官方原生 Web UI + `runner.py` 自动化启动 |
| **`kimi-remote-control`** | 官方 Web 守护封装 | `127.0.0.1:58627` → `:8443/` | 官方 `@moonshot-ai/kimi-code` (`kimi web` + 持久 `~/.kimi-code/server.token`) | 官方原生 Web UI + `runner.py` 自动化启动 |

---

## 系统架构与工程原理

```mermaid
flowchart TD
    subgraph Client ["移动端 PWA / 桌面浏览器"]
        Mobile["独立 PWA 窗口 / 移动端浏览器"]
        SW["Service Worker (api 与 SSE 零缓存旁路)"]
    end

    subgraph Tailnet ["Tailscale 私有加密网络"]
        TS["Tailscale Serve (HTTPS 自动反代)"]
    end

    subgraph Control ["统一总控与单实例守护"]
        CTL["suite_ctl.py / AI远程网页总控.bat"]
        STATE["suite_state.json (PAUSED 暂停态 / 维护窗口)"]
        WD["suite_watchdog.py (Named Mutex 单实例 + 指数退避)"]
    end

    subgraph Gateways ["4 套自建 Stdlib 网关 + 2 套官方封装"]
        PYGW["Hermes / MiMo / Claude / Codex (server.py)"]
        SHARED["shared/static/ (UI 主题 / 增强脚本 / 离线多格式预览)"]
        OFF["DSH / Kimi (runner.py -> Node Web UI)"]
    end

    Mobile -- "私有 HTTPS 访问" --> TS
    Mobile -. "静态依赖缓存 / 离线兜底" .-> SW
    TS -- "内网反向代理 (127.0.0.1)" --> PYGW
    TS -- "内网反向代理 (127.0.0.1)" --> OFF
    PYGW -- "统一路由 & Gzip / Range 分发" --> SHARED
    CTL -- "并发启停 / 状态审计 / 开机自启" --> STATE
    STATE -. "暂停与维护期抑制误拉起" .-> WD
    WD -. "30s 无代理直连探活 & Tailscale 路由自愈" .-> PYGW
    WD -. "30s 无代理直连探活 & 故障自愈" .-> OFF
```

<details>
<summary><b>展开查看核心工程设计与安全加固机制</b></summary>

1. **零硬编码凭证与全自动初始化**：4 套自建网关在首次启动或未配置密码/`MIMOCODE_WEB_SECRET` 等密钥时，自动在本地 `.env` 生成随机高强度口令与 **32 字节安全随机 HMAC 签名密钥**并打印展示，源码树中零明文私钥残留。
2. **共享前端引擎与多格式站内预览 (`shared/static/`)**：
   - 将原本各模块重复的静态依赖抽离至统一 `shared/static/`，提供统一样式主题 (`ui-theme.css`)、SVG 图标与 Tool/Diff/Terminal 智能渲染增强 (`ui-enhance.js`)、以及多格式站内预览引擎 (`file-viewer.js`，内置 `pdf.js`、`docx-preview`、`mammoth`、`xlsx`、`PptxViewJS`、`Chart.js`、`highlight.js`，零第三方 CDN 依赖)；
   - 服务端静态资源与 `/api/file` 全面支持 **Gzip 压缩传输**、**ETag (`304 Not Modified`) 缓存协商** 与 **HTTP `Range` (`206 Partial Content`) 断点分片流**（大音频/视频拖动秒开），并支持从工具调用与对话文本自动提取并注册工作区文件访问授权，定期自动清理过期上传文件。
3. **多维度安全防护边界**：
   - 登录 Cookie 启用 `HttpOnly; SameSite=Lax`（在 `X-Forwarded-Proto: https` 下自动附加 `Secure`），鉴权采用 `hmac.compare_digest` 恒定时间比对；
   - 所有写入接口强制同源 `Origin` + 自定义请求头防 CSRF 校验，登录接口内置按 IP 滑动窗口限流（连续 8 次失败返回 `429`）；
   - `/api/file` 严格限制在 `uploads/` 与授权工作区/常见安全目录（带 20s 缓存与系统敏感目录拦截），屏蔽 `.env`/`.key`/`auth.json`/`*.db` 等敏感文件，并对 `.html`/`.svg` 等主动附加 `Content-Disposition: attachment`、`X-Content-Type-Options: nosniff` 与 `Content-Security-Policy: sandbox` 杜绝同源 XSS；
   - 严谨修复 HTTP/1.1 Keep-Alive 长连接中 `HEAD` 后紧跟 `GET` 的状态复用问题。
4. **流畅的移动端 PWA 与全系 SSE 增量渲染**：
   - `manifest.webmanifest` 使用相对于清单自身目录的 `"../"` 作用域并拆分独立 `"any"` 与 `"maskable"` 图标声明，彻底兼容独立桌面安装；
   - **Hermes / MiMo / Claude / Codex 4 套网关现已全部支持实时 SSE 增量推流**、15 秒 `: keepalive` 防断连心跳、后台隐藏自动暂停轮询、恢复防抖锁与 `requestAnimationFrame` 合并渲染（思考折叠块与正文分离，不打断交互）；
   - 支持 iOS 安全区 `env(safe-area-inset-top)`、`100dvh` 动态键盘视口适配、代码一键复制与实时 **停止生成 (`abort`)**。
5. **统一守护、并发调度与防误杀体系**：
   - 移除各子目录冗余 `watchdog.py`，统一由 `suite_watchdog.py`（**Windows Named Mutex** 单实例）与 `suite_ctl.py` 协同调度；
   - `suite_ctl.py` 使用 `ThreadPoolExecutor` 并发执行多服务启停与健康探活，并通过 `suite_state.json` 实现**单服务暂停态 (`PAUSED`)** 与 **60s 启停维护窗口**（单停某个服务期间看门狗不再误拉起）；
   - 服务端与总控均使用 `tasklist` + `Win32_Process.CommandLine` 双重校验 PID，彻底防止 Windows PID 复用导致的误判；强制绕过系统代理（`ProxyHandler({})`）探活本地回环端口，具备指数退避冷却（`10s → 30s → 60s → 180s → 300s`）与子进程整树清理（`taskkill /F /T`）。

</details>

---

## 源码目录结构

```text
Agent-Remote-Control/
├── LICENSE                       # Apache-2.0 开源协议
├── README.md                     # 总项目说明文档
├── .gitignore                    # 运行态数据、密钥与依赖排除规则
├── .env.example                  # 全局说明模板
├── docs/assets/                  # 6 家官方品牌统一规格圆角图标
├── shared/static/                # 共享 UI 主题、增强渲染脚本与多格式离线预览引擎
│   ├── ui-theme.css              # 统一深浅色主题与响应式交互样式
│   ├── ui-enhance.js             # SVG 图标库、Tool/Diff/Terminal 渲染与代码高亮
│   ├── file-viewer.js            # 多格式站内预览器 (PDF / Office / Markdown / 代码 / 音视频)
│   └── ...                       # pdf.js / docx-preview / mammoth / xlsx / PptxViewJS 等离线库
├── suite_ctl.py                  # 统一控制 CLI（并发启停/暂停状态/Tailscale修复/开机自启）
├── suite_watchdog.py             # 统一单实例总守护进程
├── AI远程网页总控.bat             # Windows 交互式总控面板
├── hermes-remote-control/        # [独立模块] Hermes Agent Web 控制台 (:9220 -> /app)
├── mimocode-remote-control/      # [独立模块] Xiaomi MiMo Desktop Web 控制台 (:9221 -> /mimo)
├── claude-remote-control/        # [独立模块] Claude Code Web 控制台 (:9223 -> /claude)
├── codex-remote-control/         # [独立模块] Codex Web 控制台 (:9224 -> /codex)
├── deepseek-remote-control/      # [独立模块] DeepSeek Harness 官方 dsh web 封装 (:3080 -> /dsh)
└── kimi-remote-control/          # [独立模块] Kimi Code 官方 kimi web 封装 (:58627 -> :8443/)
```

---

## 从源码运行 (Run from Source)

### 环境依赖
- **操作系统**：Windows 10 / 11 (x64)（4 套 Python 网关核心亦兼容 Linux / macOS 的 Python 3.10+）
- **Python**：3.10 及以上版本（4 套网关与总控均 **仅使用 Python 标准库**，无需额外 `pip install`）
- **Node.js**：仅运行 `deepseek-remote-control`、`kimi-remote-control` 或需通过 npm 安装 `claude` / `codex` CLI 时需要 Node.js 20+
- **Tailscale**：本机与手机端安装并登录同一个 Tailscale 账号（仅本机 `127.0.0.1` 访问时可不装）

### 方式一：全套 6 合 1 总控启动（适合同时使用多个 Agent）

```bash
git clone https://github.com/Luofeng-Cloud/Agent-Remote-Control.git
cd Agent-Remote-Control
```

1. **交互式启动（Windows）**：直接双击根目录 **`AI远程网页总控.bat`**：
   - `[1]` 一键全开并启动总守护 / `[2]` 一键全停 / `[3]` 一键全量重启
   - `[4]` 启动或恢复单个服务 / `[5]` 暂停单个服务（标为 `PAUSED`，看门狗不自动拉起）/ `[6]` 重启单个服务
   - `[7]` 显示含令牌的 DSH / Kimi URL / `[8]` 修复 Tailscale Serve 映射 / `[9]` 注册登录后延迟 15 秒自启 / `[O]` 在默认浏览器一键打开全套本机入口
2. **命令行总控**：

```powershell
# 一键并发启动所有服务与总守护
python -X utf8 suite_ctl.py start all

# 查看服务状态与访问地址（加 --show-tokens 显示 DSH/Kimi 完整令牌）
python -X utf8 suite_ctl.py status

# 在默认浏览器一键打开全套本机 127.0.0.1 入口（自动携带 DSH/Kimi 令牌）
python -X utf8 suite_ctl.py open-local

# 暂停单个服务（进入 PAUSED 状态，总守护不会自动重启）或恢复启动
python -X utf8 suite_ctl.py stop mimo
python -X utf8 suite_ctl.py start mimo
python -X utf8 suite_ctl.py stop all
```

---

## 按需单独运行单个 Agent

如果你只需要使用其中 **1 个 Agent**，无需拉取或启动其他 5 个模块：

### 方法 A：使用 Git Sparse Checkout 仅克隆单个子目录

```bash
git clone --filter=blob:none --no-checkout https://github.com/Luofeng-Cloud/Agent-Remote-Control.git
cd Agent-Remote-Control
git sparse-checkout init --cone
# 4 套 Python 网关需同时包含 shared 与总控脚本；DSH / Kimi 可仅拉取对应子目录及总控脚本
git sparse-checkout set shared claude-remote-control
git checkout main
```

### 方法 B：独立或通过总控脚本启动

> [!TIP]
> - **首次配置初始化**：4 套自建网关（`hermes-remote-control`、`mimocode-remote-control`、`claude-remote-control`、`codex-remote-control`）若无 `.env`，启动时会自动初始化随机初始密码与 32 字节 HMAC 签名密钥并写入 `.env`；也可手工复制对应目录的 `.env.example` 为 `.env` 后按需调整。
> - **启动方式**：在完整仓库下，双击各子目录的 **`启动网站.bat` / `停止网站.bat`** 会统一委托根目录 `suite_ctl.py` 管理；在纯 Python / 跨平台环境下也可直接进入对应目录执行 `python -X utf8 server.py`（确保同级存在 `shared/static/`）。
> - **官方 Web 封装**：`deepseek-remote-control` 与 `kimi-remote-control` 首次启动如检测到缺少依赖，会自动执行 `npm install` 完成安装并拉起官方网页。

<details>
<summary><b>展开查看各独立模块快速上手与环境变量说明</b></summary>

1. **`hermes-remote-control`**：本机需已配置 Hermes CLI（`%LOCALAPPDATA%\hermes` 或 `PATH`）。现已支持实时 SSE 流 (`/api/sessions/:id/events`) 与 `/api/workspaces`；配置项见 `hermes-remote-control/.env.example`。
2. **`mimocode-remote-control`**：建议先开启小米 MiMo 桌面端以启用原生 SSE 实时流；即使关闭桌面端仍可通过只读 `mimocode.db` 回看全部历史会话。支持可选 `MIMO_PERMISSION_MODE=bypass`。
3. **`claude-remote-control`**：需提前在终端执行 `claude auth login` 或在 `claude-remote-control/.env` 中填入 `ANTHROPIC_API_KEY`。支持模型切换（含 `CLAUDE_CUSTOM_MODELS`）、`CLAUDE_PERMISSION_MODE` 与 `low/medium/high/xhigh/max` 思考强度调节。
4. **`codex-remote-control`**：需提前执行 `codex login` 或在 `codex-remote-control/.env` 中填入 `OPENAI_API_KEY`。支持模型切换（含 `CODEX_CUSTOM_MODELS`）与 `low/medium/high/xhigh` 思考深度调节。
5. **`deepseek-remote-control`**：需先在对应目录或全局安装 `@deepseek-ai/dsh` 并完成官方认证。启动后从同目录 `dsh-url.txt` 获取带 `?token=...` 一次性登录链接完成浏览器授权（Cookie 有效期内可直接访问 `/dsh/`）。
6. **`kimi-remote-control`**：需先在对应目录或全局安装 `@moonshot-ai/kimi-code` 并完成登录。默认复用 `~/.kimi-code/server.token` 持久令牌，暴露于 `:8443/`（官方前端资源固定使用根路径 `/`）。

</details>

---

## 开源协议

本项目基于 **[Apache License 2.0](./LICENSE)** 协议开源。
