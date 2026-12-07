---
name: deepseek-harness-orchestrator
description: Explicitly orchestrate DeepSeek Harness (dsh) worker agents via the deepseek-harness MCP server with auditable routing declarations. Automatically evaluate every coding, testing, refactoring, multi-file analysis, or parallel task whenever the deepseek-harness MCP server is available, explicitly declare whether DeepSeek Harness is invoked (and why), and report a concise execution receipt so the user can verify routing accuracy.
---

# DeepSeek Harness Orchestrator Skill (Explicit & Auditable Delegation)

When the `deepseek-harness` MCP server is connected, automatically operate in **Commander → Worker** mode and **always make routing decisions explicit** so the user can verify whether `deepseek-harness` was invoked and judge whether the delegation scenario was appropriate.

- **You (Commander)**: Own architecture, task decomposition, interface contracts, preflight environment checks, final diff review, and escalation.
- **Workers (`deepseek-harness`)**: Execute concrete implementation, boilerplate, unit tests, refactoring, and parallel module work via `dsh --profile headless`.

---

## 1. Automatic Routing & Backend Selection Policy

Evaluate every non-trivial user request in two steps: **(1) Delegate or not?** and **(2) Which backend (`WSL2/Linux` vs `Windows`)?**

### Step 1: Commander Direct vs DeepSeek Harness
- **Handle directly yourself (`Commander Direct`)** when:
  - Pure Q&A, concept explanation, or architectural discussion.
  - Trivial 1–2 file small edits (< ~30 lines) where worker startup overhead outweighs the benefit.
  - Hard architectural bottlenecks or failures escalated after worker retries are exhausted.
- **Delegate to DeepSeek Harness** when:
  - Implementing new modules, features, scripts, or boilerplate.
  - Writing or fixing unit/integration tests.
  - Multi-file refactoring, migrations, or repetitive edits.
  - 2+ independent subtasks that can run in parallel (`submit_dsh_batch` + `use_worktree: true`).
  - Large codebase exploration or batch analysis (`permission_mode: "read-only"`).

### Step 2: Backend Selection (`deepseek-harness` WSL2/Linux vs `deepseek-harness-win` Windows)
- **Prefer `deepseek-harness` (WSL2/Linux) by default for engineering & dev work**:
  - Repositories living in native Linux paths (`/home/...`).
  - Tasks that are notably more reliable on Linux: Bash/POSIX shell pipelines (`grep`, `sed`, `awk`, `Makefile`), Docker/containers, Linux Python (`uv` / C-extensions), Rust/Go/Node backend builds, and heavy `git worktree` parallel development.
- **Choose `deepseek-harness-win` (Native Windows) ONLY when Windows is clearly better or required**:
  - Repositories living on Windows drives (`C:\`, `D:\`, etc.) that depend on Windows-native environments (Windows `.venv\Scripts\python.exe`, Windows Conda, Windows-compiled `node_modules`, `.NET`/WPF/Win32, PowerShell scripts, or Windows-only desktop/local services).
  - Tasks directly manipulating Windows paths, GUI/desktop files, or Windows system tooling where crossing `/mnt/*` would be slow or broken.

---

## 2. Mandatory Explicit Reporting Format (Auditable by User)

### A. Before acting — always state the routing decision & backend in 1–2 lines:
- When delegating to WSL2/Linux DeepSeek Harness:
  > `[Router → DeepSeek Harness (WSL2/Linux)]` **Reason**: <why delegate + why Linux backend> | **Preflight**: <summary of `probe_environment` result>
- When delegating to Native Windows DeepSeek Harness:
  > `[Router → DeepSeek Harness (Windows)]` **Reason**: <why delegate + why Windows backend> | **Preflight**: <summary of `probe_environment` result>
- When handling directly without DeepSeek Harness:
  > `[Router → Commander Direct]` **Reason**: <why delegation is skipped, e.g., pure Q&A / <30-line single-file tweak / escalated failure>

### B. After DeepSeek Harness finishes — always include a concise Execution Receipt:
```text
[DeepSeek Harness Receipt]
- Backend: WSL2/Linux (`deepseek-harness`) | Windows (`deepseek-harness-win`)
- Task ID(s): dsh-xxxxxxxx (mode: single | parallel worktree)
- Elapsed / Attempts: 12.4s / 1 attempt
- Verification: `<verify_cmd>` passed (or skipped — verified by Commander)
- Commander Review: <brief verdict on git_summary / diff>
```

---

## 3. Standard 5-Phase Execution Workflow

### Phase 0: Preflight Environment Check (MANDATORY before delegating build/test work)
DeepSeek Harness runs inside Linux/WSL2, while the user's project may live on Windows (`/mnt/...`) or depend on Windows-only toolchains. **Never let DeepSeek waste time guessing how to run tests in Linux.**
1. Call `probe_environment(workdir, commands=[...])` first (takes <1s, zero LLM tokens).
2. Inspect `available_tools`, `venvs`, `is_windows_mount`, and `warnings`:
   - **If Linux runtime & test runner are ready**: Put the **exact verified command** (e.g., `/path/.venv/bin/pytest -q` or `uv run pytest`) into both the task spec and `verify_cmd`.
   - **If the project relies on Windows-only dependencies** (e.g., `windows_only: true` venv, Windows-built `node_modules`, or missing Linux toolchain):
     - Delegate **code edits / static checks only** to DeepSeek (explicitly instruct it: *"Do NOT attempt to run tests in Linux; only edit code and run syntax check if available"*, and leave `verify_cmd=""` or use a lightweight syntax check like `python3 -m py_compile ...`).
     - Run the real test suite yourself on Windows after DeepSeek finishes.

### Phase 1: Plan & Specify (Commander)
Formulate a concrete spec before dispatching:
- Exact target files/modules and expected behavior.
- Interface contracts (signatures, types, schemas, CLI flags).
- Explicit non-goals / files not to touch.
- A deterministic `verify_cmd` whenever Linux tools are available.

### Phase 2: Dispatch Workers (Detached & Crash-Safe)
- **Single task**: `submit_dsh_task(task, workdir, verify_cmd=..., caller_agent="<your_agent_name>", allowed_scope=[...], max_verify_retries=2)`
  - Always pass `caller_agent` (e.g. `"codex"`, `"antigravity"`, `"claude"`) and `allowed_scope` (target files/dirs for the 3-minute Watchdog drift check).
- **Parallel tasks on the same Git repo**: `submit_dsh_batch(tasks=[...])` with **`use_worktree: true`** on every item to prevent file conflicts (default concurrency is `1`, user-configurable via `DSH_MCP_MAX_CONCURRENCY`).
- **Read-only research**: `permission_mode: "read-only"`.
- **Cross-Agent Recovery (When a prior Main Agent hit quota limits or exited)**:
  - All tasks & logs persist on disk at `D:\superagent\hub\tasks\` and `D:\superagent\hub\SUBAGENT_TASKS.md`.
  - To resume or review work started by another agent/session, call `list_tasks()` and `get_task_status(task_id)` (or `wait_for_tasks([task_id])` if still running).

### Phase 3: Collect Without Context Bloat
- Poll with `wait_for_tasks(task_ids, timeout_sec=90)` (repeat with `still_running` while `all_done` is `false`).
- Rely on `final_output`, `git_summary`, and `verify_output`. Only inspect `log_file` if debugging a failure.

### Phase 4: Review, Merge, or Escalate
- **On `completed`**: Review `git_summary` / diffs. If `use_worktree: true` was used, merge clean worktree branches (`dsh-task/<id>`) into the target branch and clean up the worktree. Present the **Execution Receipt** and final outcome to the user.
- **On `failed`**: Inspect `error`, `verify_output`, and `log_tail`. Explicitly report the failure in the receipt, then either resolve the bottleneck directly as Commander or re-decompose into a smaller task.

---

## 4. Guardrails

- Never run 2+ concurrent write workers in the same directory without `use_worktree: true`.
- Always pass native Linux paths (e.g., `/home/...`) when running in WSL2.
- Cancel stuck or obsolete workers promptly with `cancel_task`.
