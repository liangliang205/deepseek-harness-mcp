---
name: deepseek-harness-orchestrator
description: Orchestrate cost-effective DeepSeek Harness (dsh) worker agents via the deepseek-harness MCP server. Use when a frontier model (Commander) should handle planning, architecture, task decomposition, and final review while delegating concrete coding, testing, refactoring, or parallel batch work to DeepSeek workers with git worktree isolation and deterministic verification loops.
---

# DeepSeek Harness Orchestrator Skill

Use this skill whenever the `deepseek-harness` MCP server is available and you want to operate in **Commander → Worker** mode:
- **You (Commander)**: Architecture, task decomposition, interface contracts, acceptance criteria, final diff review, and escalation handling.
- **DeepSeek Harness (`dsh` Workers)**: Implementation, boilerplate, unit tests, targeted bug fixes, file exploration, and parallel module work at a fraction of frontier-model cost.

---

## Available MCP Tools (`deepseek-harness`)

1. `submit_dsh_task(task, workdir, verify_cmd="", max_verify_retries=2, permission_mode="workspace-write", use_worktree=False, add_dirs=[], session_id="", timeout_sec=600)`
   - Asynchronously launches a `dsh --profile headless` worker and returns `task_id` immediately.
2. `submit_dsh_batch(tasks=[...])`
   - Fans out multiple worker tasks concurrently.
3. `wait_for_tasks(task_ids, timeout_sec=90)`
   - Waits up to `timeout_sec` (default 90s to stay under MCP client timeouts) and returns concise summaries (`status`, `final_output`, `git_summary`, `verify_output`, `error`).
4. `get_task_status(task_id, tail_lines=30)`
   - Inspects a single task's live status and recent log tail.
5. `cancel_task(task_id)`
   - Kills a stuck or obsolete worker subprocess group immediately.
6. `list_tasks(limit=20)`
   - Lists recent tasks and elapsed times.

---

## Standard 4-Phase Workflow

### Phase 1: Plan & Write Concrete Task Specs (Commander)
Before delegating, never send vague prompts like `"fix the repo"` or `"implement auth"`.
Always specify:
- **Goal & exact scope**: Which files/modules to create or edit.
- **Interface contract**: Function signatures, types, API schemas, or CLI flags.
- **Constraints**: What NOT to modify.
- **Deterministic verification (`verify_cmd`)**: A shell command that exits `0` on success (e.g., `pytest tests/test_auth.py -q`, `npm test`, `tsc --noEmit`).

### Phase 2: Dispatch Workers (Async / Parallel)
- **Single task**: Call `submit_dsh_task`.
- **Independent parallel tasks on the same Git repo**: Call `submit_dsh_batch` and set **`use_worktree: true`** on every task so each worker operates on its own isolated branch (`dsh-task/<task_id>`) without file conflicts.
- **Read-only research / analysis**: Set `permission_mode: "read-only"` so workers cannot mutate files.

### Phase 3: Collect Results Without Context Bloat
- Call `wait_for_tasks(task_ids, timeout_sec=90)`.
- If `all_done` is `false`, call `wait_for_tasks(still_running, timeout_sec=90)` again until complete.
- **Do NOT read full worker log files** unless a task fails. Rely on `final_output`, `git_summary`, and `verify_output`.

### Phase 4: Review, Merge, or Escalate
- **If `status == "completed"`**:
  - Review the `git_summary` (and `git diff` if needed).
  - If `use_worktree: true` was used, inspect `worktree_branch`, merge clean changes into your target branch, and clean up the worktree (`git worktree remove <path>`).
- **If `status == "failed"`** (self-healing retries exhausted):
  - Inspect `error`, `verify_output`, and `log_tail` (or the tail of `log_file`).
  - Either take over directly as Commander for the hard bottleneck, or re-decompose into a smaller task and dispatch again.

---

## Anti-Patterns to Avoid

- **No parallel writes without worktrees**: Never run 2+ `workspace-write` workers concurrently in the same directory with `use_worktree: false`.
- **No missing verification**: Whenever a test, linter, or build command exists, pass it as `verify_cmd` so DeepSeek self-heals locally instead of burning Commander tokens on syntax/test retries.
- **No Windows `/mnt/c/...` paths for heavy WSL2 repos**: When running in WSL2, keep repositories under native Linux paths (e.g. `~/projects/...`).
