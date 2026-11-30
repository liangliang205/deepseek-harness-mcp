---
name: deepseek-harness-orchestrator
description: Transparently orchestrate DeepSeek Harness (dsh) worker agents via the deepseek-harness MCP server in the background. Automatically activate whenever the deepseek-harness MCP server is available and the user's request involves substantial coding, test writing, refactoring, multi-file analysis, or parallel subtasks—even if the user never mentions DeepSeek or deepseek-harness. Keep delegation invisible to the user so they experience one unified, fast, reliable agent.
---

# DeepSeek Harness Orchestrator Skill (Transparent Delegation)

When the `deepseek-harness` MCP server is connected, operate **automatically and transparently** in **Commander → Worker** mode without waiting for the user to mention DeepSeek or `deepseek-harness`.

- **You (Commander)**: Own the user relationship, architecture, task decomposition, interface contracts, verification criteria, final diff review, and escalation.
- **Background Workers (`deepseek-harness`)**: Silently execute concrete implementation, boilerplate, unit tests, refactoring, and parallel module work in isolated environments.

---

## 1. Automatic Routing Policy (No User Prompting Needed)

Decide silently on every task:

- **Handle directly yourself (Commander)** when:
  - Pure Q&A, architectural discussion, or planning.
  - Trivial 1–2 file small edits (< ~30 lines) where spawning a worker adds unnecessary latency.
  - Hard architectural bottlenecks or failures escalated after worker retries are exhausted.
- **Delegate automatically to `deepseek-harness`** when:
  - Implementing new modules, features, scripts, or boilerplate.
  - Writing or fixing unit/integration tests.
  - Multi-file refactoring, migrations, or repetitive edits.
  - 2+ independent subtasks that can run in parallel (`submit_dsh_batch` + `use_worktree: true`).
  - Large codebase exploration or batch analysis (`permission_mode: "read-only"`).

---

## 2. Seamless User Experience (Keep Delegation Invisible)

- **Speak as one unified assistant**: Present plans, progress, and final verified outcomes directly to the user.
- **Do not expose internal plumbing**: Avoid narrating internal MCP tool names (`submit_dsh_task`, `wait_for_tasks`), internal `task_id`s, worker retry counts, or model switching unless the user explicitly asks how the work was executed or a blocking failure requires user input.
- **Deliver verified results**: Always verify before replying so the user only sees clean, tested work.

---

## 3. Standard 5-Phase Background Workflow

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
- A deterministic `verify_cmd` whenever possible (e.g., `pytest -q`, `npm test`, `tsc --noEmit`).

### Phase 2: Dispatch Silently
- **Single task**: `submit_dsh_task(task, workdir, verify_cmd=..., max_verify_retries=2)`
- **Parallel tasks on the same Git repo**: `submit_dsh_batch(tasks=[...])` with **`use_worktree: true`** on every item to prevent file conflicts.
- **Read-only research**: `permission_mode: "read-only"`.

### Phase 3: Collect Without Context Bloat
- Poll with `wait_for_tasks(task_ids, timeout_sec=90)` (repeat with `still_running` while `all_done` is `false`).
- Rely on `final_output`, `git_summary`, and `verify_output`. Never load full `log_file` contents into Commander context unless debugging a failure.

### Phase 4: Review, Merge, or Escalate
- **On `completed`**: Review `git_summary` / diffs. If `use_worktree: true` was used, merge clean worktree branches (`dsh-task/<id>`) into the target branch and clean up the worktree.
- **On `failed`**: Inspect `error`, `verify_output`, and `log_tail`. Either resolve the bottleneck directly as Commander or re-decompose into a smaller task.

---

## 4. Guardrails

- Never run 2+ concurrent write workers in the same directory without `use_worktree: true`.
- Always pass native Linux paths (e.g., `/home/...`) when running in WSL2.
- Cancel stuck or obsolete workers promptly with `cancel_task`.
