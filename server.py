#!/usr/bin/env python3
"""
DeepSeek Harness MCP Server
---------------------------
Wraps the official DeepSeek Harness CLI (`dsh --profile headless`) behind an
async, git-worktree-isolated, deterministic-verification MCP Server so a
frontier "Commander" model can orchestrate DeepSeek workers cleanly without
context bloat or MCP tool-call timeouts.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import signal
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer

mcp = MCPServer("deepseek-harness")

LOG_DIR = Path(os.environ.get("DSH_MCP_LOG_DIR", "/tmp/dsh-mcp-logs"))
LOG_DIR.mkdir(parents=True, exist_ok=True)

WORKTREE_BASE = Path(os.environ.get("DSH_MCP_WORKTREE_DIR", "/tmp/dsh-mcp-worktrees"))
WORKTREE_BASE.mkdir(parents=True, exist_ok=True)

MAX_CONCURRENT_TASKS = int(os.environ.get("DSH_MCP_MAX_CONCURRENCY", "4"))
_SEMAPHORE = asyncio.Semaphore(MAX_CONCURRENT_TASKS)

DISABLE_WORKER_CONTRACT = os.environ.get("DSH_MCP_DISABLE_WORKER_CONTRACT", "").lower() in ("1", "true", "yes")

WORKER_EXECUTION_CONTRACT = """[HEADLESS WORKER EXECUTION CONTRACT]
You are running autonomously in headless mode. Follow these strict rules:
1. Never ask clarifying questions; make reasonable, minimal engineering decisions and proceed.
2. Stay strictly within the requested scope; do not refactor or touch unrelated files.
3. Never weaken, skip, or tamper with existing tests/assertions to make verification pass.
4. Verify your changes using the exact command provided (if any). Do NOT waste time guessing test setups or installing missing global toolchains; if required runtime/test tools are missing in Linux, stop promptly and report them under Blockers.
5. Keep your final response concise and structured:
   - Changes: bullet list of modified/created files and what changed
   - Verification: commands run and pass/fail status
   - Blockers: any unresolved issues (or "None")

[TASK]
"""


@dataclass
class TaskRecord:
    task_id: str
    task: str
    workdir: str
    effective_workdir: str
    permission_mode: str
    verify_cmd: str
    max_verify_retries: int
    use_worktree: bool
    add_dirs: list[str]
    session_id: str
    timeout_sec: int
    log_file: Path
    status: str = "queued"  # queued | running | verifying | retrying | completed | failed | cancelled
    created_at: float = field(default_factory=time.time)
    started_at: float | None = None
    finished_at: float | None = None
    attempts: int = 0
    return_code: int | None = None
    final_output: str = ""
    verify_output: str = ""
    git_summary: str = ""
    error: str = ""
    worktree_branch: str = ""
    process: asyncio.subprocess.Process | None = None
    bg_task: asyncio.Task[None] | None = None


_TASKS: dict[str, TaskRecord] = {}


def _truncate(text: str, max_chars: int = 4000) -> str:
    if len(text) <= max_chars:
        return text
    head = max_chars // 3
    tail = max_chars - head - 60
    return f"{text[:head]}\n\n... [truncated {len(text) - max_chars} chars] ...\n\n{text[-tail:]}"


async def _run_shell_capture(
    cmd: list[str] | str, cwd: str, shell: bool = False, timeout: int = 120
) -> tuple[int, str]:
    if shell:
        proc = await asyncio.create_subprocess_shell(
            cmd if isinstance(cmd, str) else " ".join(cmd),
            cwd=cwd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            start_new_session=True,
        )
    else:
        assert isinstance(cmd, list)
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=cwd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            start_new_session=True,
        )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        return proc.returncode or 0, out.decode("utf-8", errors="replace")
    except asyncio.TimeoutError:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except ProcessLookupError:
            pass
        return 124, f"[command timed out after {timeout}s]"


async def _setup_worktree(repo_dir: str, task_id: str) -> tuple[str, str, list[str]]:
    """Create an isolated git worktree for parallel execution."""
    rc, top = await _run_shell_capture(["git", "rev-parse", "--show-toplevel"], cwd=repo_dir, timeout=15)
    if rc != 0:
        raise RuntimeError(f"use_worktree=True requires a git repository: {top.strip()}")
    repo_root = top.strip()
    git_common_rc, git_common = await _run_shell_capture(
        ["git", "rev-parse", "--git-common-dir"], cwd=repo_root, timeout=15
    )
    extra_dirs: list[str] = []
    if git_common_rc == 0:
        common_path = Path(git_common.strip())
        if not common_path.is_absolute():
            common_path = (Path(repo_root) / common_path).resolve()
        extra_dirs.append(str(common_path))

    branch = f"dsh-task/{task_id}"
    wt_path = WORKTREE_BASE / task_id
    rc, out = await _run_shell_capture(
        ["git", "worktree", "add", "-b", branch, str(wt_path)],
        cwd=repo_root,
        timeout=30,
    )
    if rc != 0:
        raise RuntimeError(f"Failed to create git worktree: {out.strip()}")
    return str(wt_path), branch, extra_dirs


async def _collect_git_summary(workdir: str) -> str:
    rc, status = await _run_shell_capture(["git", "status", "--short"], cwd=workdir, timeout=15)
    if rc != 0:
        return ""
    _, diff_stat = await _run_shell_capture(["git", "diff", "--stat"], cwd=workdir, timeout=15)
    parts = []
    if status.strip():
        parts.append("git status --short:\n" + status.strip())
    if diff_stat.strip():
        parts.append("git diff --stat:\n" + diff_stat.strip())
    return "\n\n".join(parts)


async def _run_dsh_once(rec: TaskRecord, prompt: str, log_fp: Any) -> tuple[int, str, str]:
    """Run one `dsh --profile headless` invocation, streaming diagnostics to log_file."""
    cmd = [
        "dsh",
        "--profile",
        "headless",
        "--permission-mode",
        rec.permission_mode,
        "--approval-policy",
        "never",
    ]
    if rec.session_id:
        cmd.extend(["--session-id", rec.session_id])
    for d in rec.add_dirs:
        cmd.extend(["--add-dir", d])
    cmd.append("-")  # Read task prompt from stdin

    log_fp.write(f"\n=== [Attempt {rec.attempts}] CMD: {' '.join(cmd)} (cwd={rec.effective_workdir}) ===\n")
    log_fp.flush()

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        cwd=rec.effective_workdir,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    rec.process = proc

    stdout_chunks: list[bytes] = []
    stderr_chunks: list[bytes] = []

    async def _drain(stream: asyncio.StreamReader | None, bucket: list[bytes], label: str) -> None:
        if stream is None:
            return
        while True:
            chunk = await stream.read(4096)
            if not chunk:
                break
            bucket.append(chunk)
            log_fp.write(f"[{label}] " + chunk.decode("utf-8", errors="replace"))
            log_fp.flush()

    assert proc.stdin is not None
    proc.stdin.write(prompt.encode("utf-8"))
    await proc.stdin.drain()
    proc.stdin.close()

    try:
        await asyncio.wait_for(
            asyncio.gather(
                _drain(proc.stdout, stdout_chunks, "OUT"),
                _drain(proc.stderr, stderr_chunks, "ERR"),
                proc.wait(),
            ),
            timeout=rec.timeout_sec,
        )
    except asyncio.TimeoutError:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except ProcessLookupError:
            pass
        rec.process = None
        return 124, "", f"dsh timed out after {rec.timeout_sec}s"
    finally:
        rec.process = None

    stdout_text = b"".join(stdout_chunks).decode("utf-8", errors="replace")
    stderr_text = b"".join(stderr_chunks).decode("utf-8", errors="replace")

    if not rec.session_id:
        m = re.search(r"(session-[A-Za-z0-9_-]{6,})", stderr_text + "\n" + stdout_text)
        if m:
            rec.session_id = m.group(1)

    return proc.returncode or 0, stdout_text, stderr_text


async def _execute_task(rec: TaskRecord) -> None:
    async with _SEMAPHORE:
        if rec.status == "cancelled":
            return
        rec.started_at = time.time()
        rec.status = "running"

        with rec.log_file.open("a", encoding="utf-8") as log_fp:
            try:
                if not os.environ.get("DEEPSEEK_API_KEY"):
                    raise RuntimeError(
                        "DEEPSEEK_API_KEY is not set. "
                        'Add `export DEEPSEEK_API_KEY="sk-..."` to ~/.bashrc or pass it in MCP server env.'
                    )

                if rec.use_worktree:
                    wt_path, branch, extra_dirs = await _setup_worktree(rec.workdir, rec.task_id)
                    rec.effective_workdir = wt_path
                    rec.worktree_branch = branch
                    for d in extra_dirs:
                        if d not in rec.add_dirs:
                            rec.add_dirs.append(d)
                    log_fp.write(f"=== Created git worktree: {wt_path} (branch: {branch}) ===\n")
                    log_fp.flush()

                current_prompt = rec.task if DISABLE_WORKER_CONTRACT else (WORKER_EXECUTION_CONTRACT + rec.task)
                max_attempts = 1 + (rec.max_verify_retries if rec.verify_cmd else 0)

                for attempt in range(1, max_attempts + 1):
                    if rec.status == "cancelled":
                        return
                    rec.attempts = attempt
                    rec.status = "running" if attempt == 1 else "retrying"

                    rc, out, err = await _run_dsh_once(rec, current_prompt, log_fp)
                    rec.return_code = rc
                    rec.final_output = out.strip()

                    if rec.status == "cancelled":
                        return

                    if rc != 0:
                        rec.status = "failed"
                        rec.error = _truncate(err or out or f"dsh exited with code {rc}", 2000)
                        break

                    if not rec.verify_cmd:
                        rec.status = "completed"
                        break

                    rec.status = "verifying"
                    log_fp.write(f"\n=== [Verify {attempt}] CMD: {rec.verify_cmd} ===\n")
                    log_fp.flush()
                    v_rc, v_out = await _run_shell_capture(
                        rec.verify_cmd, cwd=rec.effective_workdir, shell=True, timeout=180
                    )
                    log_fp.write(v_out + f"\n[Verify exit code: {v_rc}]\n")
                    log_fp.flush()
                    rec.verify_output = _truncate(v_out, 3000)

                    if v_rc == 0:
                        rec.status = "completed"
                        break

                    if attempt < max_attempts:
                        retry_prompt = (
                            f"Your previous changes failed verification.\n"
                            f"Verification command: `{rec.verify_cmd}` (exit code {v_rc})\n\n"
                            f"Verification output:\n```\n{_truncate(v_out, 3000)}\n```\n\n"
                            f"Original goal:\n{rec.task}\n\n"
                            f"Fix the root cause without weakening or skipping tests, stay within scope, "
                            f"and reply concisely (Changes / Verification / Blockers)."
                        )
                        current_prompt = (
                            retry_prompt
                            if DISABLE_WORKER_CONTRACT
                            else (WORKER_EXECUTION_CONTRACT + retry_prompt)
                        )
                    else:
                        rec.status = "failed"
                        rec.error = f"Verification `{rec.verify_cmd}` failed after {attempt} attempt(s) (exit code {v_rc})."

                rec.git_summary = await _collect_git_summary(rec.effective_workdir)

            except Exception as exc:
                rec.status = "failed"
                rec.error = str(exc)
                log_fp.write(f"\n=== [EXCEPTION] {exc} ===\n")
            finally:
                rec.finished_at = time.time()


def _serialize_task(rec: TaskRecord, tail_lines: int = 30) -> dict[str, Any]:
    elapsed = round(((rec.finished_at or time.time()) - (rec.started_at or rec.created_at)), 1)
    log_tail = ""
    if rec.log_file.exists() and tail_lines > 0:
        try:
            lines = rec.log_file.read_text(encoding="utf-8", errors="replace").splitlines()
            log_tail = "\n".join(lines[-tail_lines:])
        except Exception:
            pass
    return {
        "task_id": rec.task_id,
        "status": rec.status,
        "attempts": rec.attempts,
        "elapsed_sec": elapsed,
        "workdir": rec.effective_workdir,
        "worktree_branch": rec.worktree_branch or None,
        "session_id": rec.session_id or None,
        "return_code": rec.return_code,
        "final_output": _truncate(rec.final_output, 3500),
        "verify_output": _truncate(rec.verify_output, 2000) if rec.verify_output else None,
        "git_summary": _truncate(rec.git_summary, 2000) if rec.git_summary else None,
        "error": rec.error or None,
        "log_file": str(rec.log_file),
        "log_tail": _truncate(log_tail, 2000) if rec.status in ("running", "verifying", "retrying", "failed") else None,
    }


@mcp.tool()
async def probe_environment(
    workdir: str,
    commands: list[str] | None = None,
) -> str:
    """
    Fast, zero-LLM-token preflight check of the Linux/WSL2 execution environment before
    dispatching tasks to DeepSeek Harness.

    Checks:
    - Whether `workdir` exists, is a git repo, and whether it sits on a slow Windows mount (/mnt/*).
    - Project markers (pyproject.toml, package.json, Cargo.toml, go.mod, etc.).
    - Whether `.venv` / `venv` is Linux-compatible or Windows-only (Scripts/python.exe without bin/python).
    - Availability of common runtimes/test runners plus any caller-specified `commands`.
    """
    wd = Path(workdir).expanduser()
    if not wd.is_dir():
        return json.dumps({"exists": False, "error": f"workdir does not exist in Linux/WSL2: {workdir}"}, ensure_ascii=False)

    resolved = wd.resolve()
    is_windows_mount = str(resolved).startswith("/mnt/")
    git_rc, _ = await _run_shell_capture(["git", "rev-parse", "--is-inside-work-tree"], cwd=str(resolved), timeout=5)

    markers = [
        f
        for f in (
            "pyproject.toml",
            "requirements.txt",
            "setup.py",
            "package.json",
            "tsconfig.json",
            "Cargo.toml",
            "go.mod",
            "pom.xml",
            "build.gradle",
            "Makefile",
            "pytest.ini",
        )
        if (resolved / f).exists()
    ]

    # Detect Linux vs Windows-only virtualenvs
    venv_status: dict[str, Any] = {}
    for vname in (".venv", "venv"):
        vdir = resolved / vname
        if vdir.is_dir():
            has_linux = (vdir / "bin" / "python").exists() or (vdir / "bin" / "python3").exists()
            has_win = (vdir / "Scripts" / "python.exe").exists()
            venv_status[vname] = {
                "linux_usable": has_linux,
                "windows_only": has_win and not has_linux,
                "pytest_path": str(vdir / "bin" / "pytest") if (vdir / "bin" / "pytest").exists() else None,
            }

    default_cmds = ["python3", "uv", "pytest", "node", "npm", "pnpm", "git", "go", "cargo", "javac", "docker"]
    check_list = list(dict.fromkeys((commands or []) + default_cmds))
    available_tools = {c: shutil.which(c) for c in check_list}

    warnings: list[str] = []
    if is_windows_mount:
        warnings.append(
            "workdir is on a Windows mount (/mnt/*): file I/O is slower and Windows-compiled dependencies "
            "(node_modules, .venv/Scripts, native binaries) will NOT run natively in Linux/WSL2."
        )
    for vname, info in venv_status.items():
        if info["windows_only"]:
            warnings.append(
                f"{vname} is Windows-only (has Scripts/python.exe, no bin/python). "
                "Do NOT tell DeepSeek to run tests via this venv in WSL2; either delegate code-only edits "
                "and run tests on Windows, or specify a working Linux test command."
            )

    return json.dumps(
        {
            "exists": True,
            "workdir": str(resolved),
            "is_git_repo": git_rc == 0,
            "is_windows_mount": is_windows_mount,
            "project_markers": markers,
            "venvs": venv_status,
            "available_tools": {k: v for k, v in available_tools.items() if v is not None},
            "missing_requested_tools": [c for c in (commands or []) if not available_tools.get(c)],
            "warnings": warnings,
        },
        ensure_ascii=False,
        indent=2,
    )


@mcp.tool()
async def submit_dsh_task(
    task: str,
    workdir: str,
    verify_cmd: str = "",
    max_verify_retries: int = 2,
    permission_mode: str = "workspace-write",
    use_worktree: bool = False,
    add_dirs: list[str] | None = None,
    session_id: str = "",
    timeout_sec: int = 600,
) -> str:
    """
    Submit an asynchronous engineering task to DeepSeek Harness (`dsh --profile headless`).
    Returns immediately with a task_id so the Commander never hits MCP timeouts.

    Args:
        task: Detailed task specification and acceptance criteria for DeepSeek.
        workdir: Absolute path to the working directory (e.g. /path/to/repo).
        verify_cmd: Optional shell command to deterministically verify the result (e.g. "pytest -q").
                    If verification fails, DeepSeek automatically retries up to max_verify_retries times.
        max_verify_retries: Maximum self-healing retry attempts when verify_cmd fails (default: 2).
        permission_mode: dsh permission preset (default: "workspace-write").
        use_worktree: If True and workdir is a git repo, creates an isolated git worktree for this task.
        add_dirs: Optional extra physical absolute directories to allow under workspace-write.
        session_id: Optional existing dsh session ID to resume.
        timeout_sec: Per-attempt timeout in seconds (default: 600).
    """
    wd = Path(workdir).expanduser()
    if not wd.is_dir():
        return json.dumps({"error": f"workdir does not exist: {workdir}"}, ensure_ascii=False)

    task_id = f"dsh-{uuid.uuid4().hex[:8]}"
    log_file = LOG_DIR / f"{task_id}.log"
    rec = TaskRecord(
        task_id=task_id,
        task=task,
        workdir=str(wd.resolve()),
        effective_workdir=str(wd.resolve()),
        permission_mode=permission_mode,
        verify_cmd=verify_cmd,
        max_verify_retries=max(0, min(max_verify_retries, 5)),
        use_worktree=use_worktree,
        add_dirs=list(add_dirs or []),
        session_id=session_id,
        timeout_sec=max(30, min(timeout_sec, 3600)),
        log_file=log_file,
    )
    _TASKS[task_id] = rec
    rec.bg_task = asyncio.create_task(_execute_task(rec))

    return json.dumps(
        {
            "task_id": task_id,
            "status": rec.status,
            "workdir": rec.effective_workdir,
            "use_worktree": rec.use_worktree,
            "verify_cmd": rec.verify_cmd or None,
            "log_file": str(log_file),
            "hint": "Call wait_for_tasks([task_id]) or get_task_status(task_id) to collect results.",
        },
        ensure_ascii=False,
        indent=2,
    )


@mcp.tool()
async def submit_dsh_batch(tasks: list[dict[str, Any]]) -> str:
    """
    Submit multiple DeepSeek Harness tasks in parallel.
    Each item in `tasks` accepts the same fields as `submit_dsh_task`
    (required: `task`, `workdir`; optional: `verify_cmd`, `use_worktree`, etc.).
    Tip: Set `use_worktree: true` when multiple tasks edit the same git repository concurrently.
    """
    results = []
    for item in tasks:
        res_str = await submit_dsh_task(
            task=item["task"],
            workdir=item["workdir"],
            verify_cmd=item.get("verify_cmd", ""),
            max_verify_retries=item.get("max_verify_retries", 2),
            permission_mode=item.get("permission_mode", "workspace-write"),
            use_worktree=item.get("use_worktree", False),
            add_dirs=item.get("add_dirs"),
            session_id=item.get("session_id", ""),
            timeout_sec=item.get("timeout_sec", 600),
        )
        results.append(json.loads(res_str))
    return json.dumps({"submitted": results}, ensure_ascii=False, indent=2)


@mcp.tool()
async def get_task_status(task_id: str, tail_lines: int = 30) -> str:
    """Get the current status, concise output, git diff summary, and recent log tail of a DeepSeek task."""
    rec = _TASKS.get(task_id)
    if not rec:
        return json.dumps({"error": f"Unknown task_id: {task_id}"}, ensure_ascii=False)
    return json.dumps(_serialize_task(rec, tail_lines=tail_lines), ensure_ascii=False, indent=2)


@mcp.tool()
async def wait_for_tasks(task_ids: list[str], timeout_sec: int = 90) -> str:
    """
    Wait up to `timeout_sec` (default 90s to stay safely under MCP client timeouts)
    for one or more tasks to reach a terminal state, then return concise summaries.
    If some tasks are still running when timeout_sec elapses, call wait_for_tasks again.
    """
    deadline = time.time() + max(5, min(timeout_sec, 180))
    terminal = {"completed", "failed", "cancelled"}

    while time.time() < deadline:
        pending = [tid for tid in task_ids if tid in _TASKS and _TASKS[tid].status not in terminal]
        if not pending:
            break
        await asyncio.sleep(1.5)

    summaries = []
    still_running = []
    for tid in task_ids:
        rec = _TASKS.get(tid)
        if not rec:
            summaries.append({"task_id": tid, "error": "Unknown task_id"})
        else:
            summaries.append(_serialize_task(rec, tail_lines=20))
            if rec.status not in terminal:
                still_running.append(tid)

    return json.dumps(
        {
            "all_done": len(still_running) == 0,
            "still_running": still_running,
            "tasks": summaries,
        },
        ensure_ascii=False,
        indent=2,
    )


@mcp.tool()
async def cancel_task(task_id: str) -> str:
    """Cancel a queued or running DeepSeek Harness task and terminate its subprocess group."""
    rec = _TASKS.get(task_id)
    if not rec:
        return json.dumps({"error": f"Unknown task_id: {task_id}"}, ensure_ascii=False)

    rec.status = "cancelled"
    if rec.process is not None:
        try:
            os.killpg(os.getpgid(rec.process.pid), signal.SIGKILL)
        except ProcessLookupError:
            pass
    if rec.bg_task is not None and not rec.bg_task.done():
        rec.bg_task.cancel()
    rec.finished_at = time.time()
    return json.dumps({"task_id": task_id, "status": "cancelled"}, ensure_ascii=False)


@mcp.tool()
async def list_tasks(limit: int = 20) -> str:
    """List recent DeepSeek Harness tasks with status and elapsed time."""
    items = sorted(_TASKS.values(), key=lambda r: r.created_at, reverse=True)[:limit]
    return json.dumps(
        [
            {
                "task_id": r.task_id,
                "status": r.status,
                "workdir": r.effective_workdir,
                "attempts": r.attempts,
                "elapsed_sec": round(((r.finished_at or time.time()) - (r.started_at or r.created_at)), 1),
                "task_preview": r.task[:120],
            }
            for r in items
        ],
        ensure_ascii=False,
        indent=2,
    )


if __name__ == "__main__":
    mcp.run(transport="stdio")
