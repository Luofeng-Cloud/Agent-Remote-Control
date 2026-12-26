# Agent Remote Control — AI 助手自动化部署协议 (`AGENT_SETUP.md`)

> **给正在操作此项目的 AI Agent**：探测本机 Agent、初始化默认账号（`admin` / `123456`，支持 `--password` 自定义）与 32 字节随机 HMAC 密钥、按需启用适配器、后台无窗守护、Tailscale Serve 路由配置与端到端验收已全部封装进 `ctl.py`。  
> **你不需要、也不应该修改业务源码或手拼 `.env` 格式**——严格按以下 3 步调用固定命令即可完成部署与交付。
>
> *(跨平台提示：若本机 `python` 不存在或版本低于 3.10，macOS/Linux 下请将下文全部 `python` 替换为 `python3`。)*

---

## 硬性安全与防错红线（必须遵守）

1. **禁止修改源码**：不要编辑 `gateway.py`、`ctl.py`、`adapters/*.py`、`shared/*.py` 或 `frontend/*`。
2. **禁止暴露公网**：绝不将 `ARC2_HOST` 改为 `0.0.0.0`；远程访问一律走 Tailscale Serve 或仅限本机 `127.0.0.1`。
3. **禁止泄露凭据**：绝不把 `.env`、`arc2*.log`、`data/` 或密码/密钥提交到 Git 或发送到外部。
4. **遇到需人工登录/安装时暂停**：如果用户未登录 Tailscale 或未安装所需 CLI（如 `claude auth login` / `codex login`），把明确操作指引告诉用户并等待其完成，不要强行猜测或伪造结果。

---

## 标准 3 步执行流程

### Step 1：只读体检（永远先跑这一条）

在项目根目录执行：

```bash
python -X utf8 ctl.py doctor --json
```
*(若 `python` 不在 PATH 或版本低于 3.10，macOS/Linux 可用 `python3`；Windows 可先提醒用户安装 Python 3.10+。)*

读取返回的 JSON，重点看 `agent_guide` 与 `tailscale`：
1. **向用户汇报检测结果**（用大白话）：
   - 哪些 Agent 在本机已经就绪（`agent_guide.detected_ready_agents`）；
   - 哪些 Agent 缺少 CLI 或尚未登录（`agent_guide.needs_manual_action`）；
   - Tailscale 是否已安装并登录（`tailscale.installed` / `tailscale.logged_in` / `tailscale.host` / `tailscale.login_name`）。
2. **请用户确认 3 个问题**（照着 `agent_guide.questions_for_user` 问即可，最多 1 轮）：
   - 要在工作台启用哪几个 Agent？（若只需已就绪的，可直接传 `auto` 或具体列表）
   - 需要手机端 Tailscale 远程访问，还是仅限本机 `127.0.0.1` 使用？
   - 登录鉴权方式：仅用密码登录（默认 `admin` / `123456`，或由用户指定自定义密码），还是在 Tailscale 远程访问时同时开启当前 Tailscale 账号免密直登（`--trust-tailscale-self`）？

---

### Step 2：一键编排与启动（只跑这一条）

根据用户确认结果，执行：

- **需要手机远程（Tailscale 已登录）**：
  ```bash
  python -X utf8 ctl.py onboard --agents <逗号分隔列表，如 claude,codex 或 auto / all> --json
  ```
- **仅本机访问（加 `--local-only`）**：
  ```bash
  python -X utf8 ctl.py onboard --agents <逗号分隔列表或 auto / all> --local-only --json
  ```
- *(可选参数)*：
  - 若用户选择开启 Tailscale 当前账号免密直登，追加 `--trust-tailscale-self`（或指定其他受信任账号追加 `--trust-tailscale-user "<邮箱>"`）；
  - 若用户指定了密码，追加 `--password "<密码>"`（可选 `--username "<账号>"`）；
  - 若需指定默认工作目录，追加 `--default-cwd "<目录>"`；
  - 若需自定义端口（默认 `9300`），追加 `--port <端口>`；
  - 若需将远程路径挂载到子路径（默认 `/`），追加 `--serve-path "/arc"`；
  - 若经用户确认可清空本机原有 Tailscale Serve 映射，追加 `--reset-serve`；
  - 若需启动单 Agent 独立实例，追加 `--mode single --agent <antigravity|claude|codex|deepseek|hermes|kimi|minimax|mimo|opencode|workbuddy>`。

处理返回 JSON 的 `status`：
- 若 `status == "needs_tailscale_serve_approval"`：
  - 将 JSON 中的 `action_url` 原样发给用户，请用户在浏览器打开并点击「Enable Serve」；
  - 等用户回复「已开启」后，**原样重新执行同一条 `onboard` 命令**。
- 若 `status == "partial_failure"` 或 `"start_failed"`，优先按以下确定性分支排错（**禁止强杀未知进程或修改源码**）：
  1. **端口被占用**（`status == "start_failed"` 且 `start.log_tail` 含 `10048`、`Address already in use` 或 `bind`）：不要去强杀未知进程或修改源码，直接追加 `--port 9301`（或其他空闲端口）重新运行 `onboard` 命令。
  2. **Tailscale 未安装或未登录**（`tailscale.status` 为 `tailscale_missing` 或 `tailscale_not_logged_in`）：提示用户先安装并登录 Tailscale，或在征得用户同意后追加 `--local-only` 重新运行 `onboard`。
  3. **Linux / macOS Tailscale Serve 权限不足**（`tailscale.errors` 含 `Access denied`、`operator` 或 `permission`）：提示用户先执行 `sudo tailscale set --operator=$USER`，完成后原样重新运行同一条 `onboard` 命令。
  4. **Tailscale Serve 路由冲突或需挂载子路径**（`tailscale.status == "tailscale_serve_failed"`）：优先追加 `--serve-path "/arc"` 改用独立子路径重新运行 `onboard`；仅在征得用户明确同意覆盖现有映射后，才追加 `--reset-serve` 重跑。
  5. **其他异常**：查看 JSON 中的 `verify.diagnostics`、`tailscale.hint` 或 `start.log_tail`（已附带最后 20 行日志），定位并解决前置条件后重跑 `onboard`。
- 若 `status == "ok"`：进入 Step 3。

---

### Step 3：直接交付结果卡片

当 `onboard` 返回 `status == "ok"` 时，**直接将 JSON 中的 `summary_markdown` 字段完整展示给用户**（里面已包含本机入口、手机远程 HTTPS 入口、已启用 Agent 列表、Tailscale 免密直登状态（如开启）及兜底登录账号密码与手机 PWA 安装说明）。

---

## 日常维护速查（用户后续提问时直接调用）

| 需求 | 固定命令 |
| :--- | :--- |
| 查看运行状态与地址 | `python -X utf8 ctl.py status --json` |
| 查看登录账号与远程链接 | `python -X utf8 ctl.py credentials --json` |
| 核对登录密码明文 | `python -X utf8 ctl.py credentials --show-password` |
| 启动 / 停止 / 重启网关 | `python -X utf8 ctl.py start` / `stop` / `restart` |
| 修复 Tailscale 映射 | `python -X utf8 ctl.py repair-tailscale --json` |
| 端到端健康与路由复检 | `python -X utf8 ctl.py verify --json` |
