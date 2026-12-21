# Claude Code Project Guide

If the user asks to deploy, configure, diagnose, or manage **Agent Remote Control**:

1. Read [`AGENT_SETUP.md`](./AGENT_SETUP.md) and follow its exact 3-step procedure.
2. Start with `python -X utf8 ctl.py doctor --json`.
3. Deploy via `python -X utf8 ctl.py onboard --agents <keys|auto|all> --json` (add `--local-only` if Tailscale is not needed; do not hand-edit `.env` or source code).
4. Never bind `0.0.0.0` or commit `.env`, `arc2*.log`, or `data/`.
