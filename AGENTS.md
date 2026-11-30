# AGENTS.md — DeepSeek Harness MCP Server

This repository implements an MCP Server (`server.py`) and Agent Skill (`skills/deepseek-harness-orchestrator/SKILL.md`) that wraps the official DeepSeek Harness CLI (`dsh --profile headless`).

## Architecture
- `server.py`: Python `mcp>=2.0.0` (`MCPServer` over `stdio`) providing 7 async orchestration tools:
  - `probe_environment` (zero-token Linux/WSL2 preflight check before delegating tests)
  - `submit_dsh_task`
  - `submit_dsh_batch`
  - `wait_for_tasks`
  - `get_task_status`
  - `cancel_task`
  - `list_tasks`
- `run_mcp.sh`: Clean stdio launcher that silently loads `DEEPSEEK_API_KEY` / proxy exports from `~/.bashrc` or `~/.zshrc` and auto-discovers `uv` and Node `>=24` (`dsh`). **Never write anything to stdout in `run_mcp.sh` or `server.py` outside the MCP JSON-RPC transport.**
- `skills/deepseek-harness-orchestrator/SKILL.md`: Standard Agent Skill teaching Commander agents how to orchestrate DeepSeek workers.

## Development & Verification
- Dependency management: `uv sync` (uses `pyproject.toml` with `[tool.uv] package = false`).
- Smoke-test MCP stdio handshake:
  ```bash
  printf '%s\n%s\n%s\n' \
    '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2024-11-05","capabilities":{},"clientInfo":{"name":"check","version":"0.1"}}}' \
    '{"jsonrpc":"2.0","method":"notifications/initialized"}' \
    '{"jsonrpc":"2.0","id":2,"method":"tools/list","params":{}}' \
    | ./run_mcp.sh
  ```
- When delegating tasks to `deepseek-harness`:
  1. Always pass concrete specs and a deterministic `verify_cmd` whenever tests/linters exist.
  2. Set `use_worktree: true` when dispatching concurrent tasks to the same Git repository.
  3. Rely on `final_output`, `git_summary`, and `verify_output`; only inspect `log_file` when `status == "failed"`.
