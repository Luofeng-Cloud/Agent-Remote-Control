# Claude Code Project Guide

If the user asks to deploy, configure, diagnose, or manage **Agent Remote Control**:

1. Read [`AGENT_SETUP.md`](./AGENT_SETUP.md) and follow its exact 3-step procedure.
2. Start with `python -X utf8 ctl.py doctor --json` (use `python3` on macOS/Linux if `python` is missing).
3. Deploy via `python -X utf8 ctl.py onboard --agents <keys|auto|all> --json` (add `--trust-tailscale-self` for Tailscale passwordless login or `--local-only` if Tailscale is not needed; do not hand-edit `.env` or source code).
4. Never bind `0.0.0.0` or commit `.env`, `arc2*.log`, or `data/`.
5. When modifying shared UI/theme/routing/queue/checkpoint behavior, edit the shared `frontend/` and `shared/` layers (automatically synced across all 10 agents) rather than duplicating per-adapter code; see `README.md` → `统一共享层与分 Agent 差异边界` for exact boundaries.
