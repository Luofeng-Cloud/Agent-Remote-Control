# Agent Instructions

When the user asks you to set up, deploy, configure, start, check, or troubleshoot **Agent Remote Control** (from either a cloned repository or an extracted release archive):

1. **Read [`AGENT_SETUP.md`](./AGENT_SETUP.md) first** and follow its 3-step workflow strictly.
2. Always start with `python -X utf8 ctl.py doctor --json` (read-only diagnostics; use `python3` instead of `python` on macOS/Linux if `python` is missing).
3. Deploy via `python -X utf8 ctl.py onboard --agents <keys|auto|all> --json` (add `--trust-tailscale-self` for Tailscale passwordless login, or `--local-only` for local-only access; do NOT hand-edit `gateway.py`, `adapters/*.py`, `shared/*.py`, or `0.0.0.0`).
4. If `status == "needs_tailscale_serve_approval"`, show `action_url` to the user, wait for confirmation, then re-run the exact same `onboard` command.
5. On `status == "ok"`, present `summary_markdown` verbatim to the user so no URLs or credentials are missed.
6. When modifying shared UI/theme/routing/queue/checkpoint behavior, edit the shared `frontend/` and `shared/` layers (automatically synced across all 10 agents) rather than duplicating per-adapter code; see `README.md` → `统一共享层与分 Agent 差异边界` for exact boundaries.
