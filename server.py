#!/usr/bin/env python3
"""
DeepSeek Harness MCP Server (WSL2 / Linux — Persistent Detached Edition)
------------------------------------------------------------------------
Decouples `dsh --profile headless` worker execution from the Main Agent's
stdio process lifetime:
1. All task records & logs persist to `<HUB_ROOT>/tasks/` (shared across agents
   and visible on Windows at `D:\\superagent\\hub\\tasks\\`).
2. Workers run in detached background supervisor processes (`--run-worker`), so
   if the Main Agent (Codex / Antigravity / Claude) hits quota limits or exits,
   DeepSeek Harness finishes cleanly, runs `verify_cmd`, and writes its receipt.
3. Automatically maintains a human-readable live board `<HUB_ROOT>/SUBAGENT_TASKS.md`
   and runs a periodic (default 180s) progress & scope-drift Watchdog.
"""

from __future__ import annotations

import asyncio
import fnmatch
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def _resolve_hub_root() -> Path:
    env_hub = os.environ.get("DSH_MCP_HUB_DIR")
    if env_hub:
        return Path(env_hub).expanduser().resolve()
    home_link = Path.home() / "superagent-hub"
    if home_link.exists():
        return home_link.resolve()
    mnt_hub = Path("/mnt/d/superagent/hub")
    if mnt_hub.exists():
        return mnt_hub
    fallback = Path.home() / ".superagent-hub"
    fallback.mkdir(parents=True, exist_ok=True)
    return fallback


HUB_ROOT = _resolve_hub_root()
TASKS_DIR = Path(os.environ.get("DSH_MCP_TASKS_DIR", str(HUB_ROOT / "tasks")))
TASKS_DIR.mkdir(parents=True, exist_ok=True)
SLOTS_DIR = TASKS_DIR / ".slots-wsl2"
SLOTS_DIR.mkdir(parents=True, exist_ok=True)
BOARD_FILE = HUB_ROOT / "SUBAGENT_TASKS.md"

# Keep git worktrees on native Linux ext4 for full I/O speed and persistence across /tmp wipes
WORKTREE_BASE = Path(
    os.environ.get("DSH_MCP_WORKTREE_DIR", str(Path.home() / ".cache" / "dsh-mcp-worktrees"))
)
WORKTREE_BASE.mkdir(parents=True, exist_ok=True)

# Default concurrency = 1 per user architecture spec (configurable via env)
MAX_CONCURRENT_TASKS = max(1, int(os.environ.get("DSH_MCP_MAX_CONCURRENCY", "1")))
DEFAULT_WATCHDOG_SEC = max(15, int(os.environ.get("DSH_MCP_WATCHDOG_SEC", "180")))
DISABLE_WORKER_CONTRACT = os.environ.get("DSH_MCP_DISABLE_WORKER_CONTRACT", "").lower() in (
    "1",
    "true",
    "yes",
)

TERMINAL_STATUSES = {"completed", "failed", "cancelled"}
ACTIVE_STATUSES = {"queued", "running", "verifying", "retrying"}

SECRET_REDACT_RE = re.compile(
    r"(sk-(?:proj-|svcacct-|live-|ant-)?[A-Za-z0-9_-]{20,}|gh[pousr]_[A-Za-z0-9]{30,}|Bearer\s+[A-Za-z0-9._~+/=-]{24,})"
)

WORKER_EXECUTION_CONTRACT = """[HEADLESS WORKER EXECUTION CONTRACT]
You are running autonomously in headless mode. Follow these strict rules:
1. Never ask clarifying questions; make reasonable, minimal engineering decisions and proceed.
2. Stay strictly within the requested scope; do not refactor or touch unrelated files.
3. Never weaken, skip, or tamper with existing tests/assertions to make verification pass.
4. Verify your changes using the exact command provided (if any). Do NOT waste time guessing test setups or installing missing global toolchains; if required runtime/test tools are missing in Linux, stop promptly and report them under Blockers.
5. Keep your final response concise, plain-spoken, and structured:
   - Changes: bullet list of modified/created files and what changed
   - Verification: commands run and pass/fail status
   - Blockers: any unresolved issues (or "None")

[TASK]
"""


def _redact(text: str) -> str:
    if not text:
        return ""
    return SECRET_REDACT_RE.sub("[REDACTED]", text)


def _truncate(text: str, max_chars: int = 4000) -> str:
    cleaned = _redact(text)
    if len(cleaned) <= max_chars:
        return cleaned
    head = max_chars // 3
    tail = max_chars - head - 60
    return f"{cleaned[:head]}\n\n... [truncated {len(cleaned) - max_chars} chars] ...\n\n{cleaned[-tail:]}"


def _iso_utc(ts: float | None = None) -> str:
    dt = datetime.fromtimestamp(ts if ts is not None else time.time(), tz=timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _to_win_path_hint(linux_path: str) -> str | None:
    if linux_path.startswith("/mnt/") and len(linux_path) > 6 and linux_path[6] == "/":
        drive = linux_path[5].upper()
        rest = linux_path[7:].replace("/", "\\")
        return f"{drive}:\\{rest}"
    return None


def _pid_is_alive(pid: int | None) -> bool:
    if not pid or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:
        stat_text = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
        rparen = stat_text.rfind(")")
        if rparen != -1 and stat_text[rparen + 2 : rparen + 3] == "Z":
            return False
    except Exception:
        pass
    return True


def _atomic_write_text(path: Path, content: str, retries: int = 5) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.tmp-{uuid.uuid4().hex[:8]}"
    tmp.write_text(content, encoding="utf-8")
    last_err: Exception | None = None
    for i in range(retries):
        try:
            os.replace(tmp, path)
            return
        except PermissionError as err:
            last_err = err
            time.sleep(0.05 * (i + 1))
    tmp.unlink(missing_ok=True)
    if last_err:
        raise last_err


def _task_json_path(task_id: str) -> Path:
    return TASKS_DIR / f"{task_id}.json"


def _read_task_disk(task_id: str) -> dict[str, Any] | None:
    p = _task_json_path(task_id)
    if not p.exists():
        return None
    for _ in range(3):
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            time.sleep(0.03)
    return None


def _write_task_disk(rec: dict[str, Any], refresh_board: bool = True) -> None:
    rec["updated_at"] = time.time()
    _atomic_write_text(_task_json_path(rec["task_id"]), json.dumps(rec, ensure_ascii=False, indent=2) + "\n")
    if refresh_board:
        try:
            _refresh_markdown_board()
        except Exception:
            pass


def _reconcile_record_liveness(rec: dict[str, Any]) -> dict[str, Any]:
    """If a local WSL2 task claims to be active but its detached supervisor PID died, mark it failed."""
    if rec.get("backend") != "wsl2":
        return rec
    status = rec.get("status")
    if status not in ACTIVE_STATUSES:
        return rec
    runner_pid = rec.get("runner_pid")
    created_at = float(rec.get("created_at") or 0)
    # Allow a 12-second grace window right after submission while detached wsl.exe process boots
    if runner_pid is None and (time.time() - created_at) < 12.0:
        return rec
    if runner_pid and _pid_is_alive(int(runner_pid)):
        return rec
    # Re-read once to avoid racing with clean completion write
    fresh = _read_task_disk(rec["task_id"])
    if fresh and fresh.get("status") in TERMINAL_STATUSES:
        return fresh
    rec["status"] = "failed"
    rec["finished_at"] = time.time()
    rec["error"] = rec.get("error") or (
        "Worker supervisor process exited unexpectedly (e.g. WSL2 VM shutdown or external kill). "
        "Check log_file or ~/.dsh/sessions for partial progress."
    )
    _write_task_disk(rec, refresh_board=True)
    return rec


def _load_all_tasks(limit: int = 50, reconcile: bool = True) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for p in TASKS_DIR.glob("dsh-*.json"):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict) and "task_id" in data:
                if reconcile:
                    data = _reconcile_record_liveness(data)
                records.append(data)
        except Exception:
            continue
    records.sort(key=lambda r: float(r.get("created_at") or 0), reverse=True)
    return records[:limit]


def _refresh_markdown_board() -> None:
    """Render human-readable `SUBAGENT_TASKS.md` so the user always has zero-token visibility."""
    tasks = _load_all_tasks(limit=30, reconcile=False)
    active = [t for t in tasks if t.get("status") in ACTIVE_STATUSES]
    done = [t for t in tasks if t.get("status") in TERMINAL_STATUSES][:15]

    lines = [
        "# DeepSeek Harness 子 Agent 实时任务看板",
        "",
        f"> **自动刷新时间 (UTC)**：`{_iso_utc()}` ｜ **持久化目录**：`D:\\superagent\\hub\\tasks\\`",
        "> 主 Agent 即使额度耗尽退出，后台子任务仍会独立跑完并将结果写回此处；切换任意新主 Agent 调 `list_tasks` / `get_task_status` 即可无缝接盘。",
        "",
        f"## 一、正在运行 / 排队中的任务（{len(active)}）",
        "",
    ]

    if not active:
        lines.append("_当前没有正在运行的子任务。_")
        lines.append("")
    else:
        lines.append("| Task ID | 后端 | 派发方 | 状态 | 已耗时 | 看门狗最新心跳 | 工作目录 | 日志文件 |")
        lines.append("| :--- | :--- | :--- | :--- | ---: | :--- | :--- | :--- |")
        for t in active:
            start_ref = float(t.get("started_at") or t.get("created_at") or time.time())
            elapsed = f"{round(time.time() - start_ref, 1)}s"
            hb = t.get("last_heartbeat") or {}
            hb_str = f"{hb.get('verdict', 'starting')} ({hb.get('note', '-')})" if hb else "刚启动"
            log_disp = t.get("win_log_file") or t.get("log_file") or "-"
            lines.append(
                f"| `{t['task_id']}` | `{t.get('backend', '-')}` | `{t.get('caller_agent') or '-'}` "
                f"| **{t.get('status')}** (第{t.get('attempts', 0)}轮) | {elapsed} | {hb_str} "
                f"| `{t.get('effective_workdir', '-')}` | `{log_disp}` |"
            )
        lines.append("")

    lines.append(f"## 二、最近结束的任务（最近 {len(done)} 条）")
    lines.append("")

    if not done:
        lines.append("_暂无历史任务记录。_")
        lines.append("")
    else:
        for t in done:
            status = t.get("status", "unknown")
            badge = "✅ completed" if status == "completed" else ("❌ failed" if status == "failed" else "⏹️ cancelled")
            start_ref = float(t.get("started_at") or t.get("created_at") or time.time())
            end_ref = float(t.get("finished_at") or time.time())
            elapsed = round(max(0.0, end_ref - start_ref), 1)
            lines.append(
                f"### `{t['task_id']}` — {badge}（后端: `{t.get('backend')}` · 派发: `{t.get('caller_agent') or '-'}` · 耗时: `{elapsed}s` · 轮次: `{t.get('attempts', 1)}`）"
            )
            lines.append(f"- **工作目录**：`{t.get('effective_workdir')}`" + (f" (分支: `{t['worktree_branch']}`)" if t.get("worktree_branch") else ""))
            lines.append(f"- **任务摘要**：{_truncate(t.get('task', '').splitlines()[0] if t.get('task') else '', 180)}")
            if t.get("error"):
                lines.append(f"- **错误信息**：`{_truncate(t['error'], 400)}`")
            if t.get("git_summary"):
                lines.append(f"- **Git 变更**：\n  ```text\n  {_truncate(t['git_summary'], 600).replace(chr(10), chr(10) + '  ')}\n  ```")
            if t.get("final_output"):
                lines.append(
                    f"<details><summary>展开交付报告（点击查看）</summary>\n\n```markdown\n{_truncate(t['final_output'], 2000)}\n```\n</details>\n"
                )
            lines.append("")

    _atomic_write_text(BOARD_FILE, "\n".join(lines) + "\n")


# ---------------------------------------------------------------------------
# Concurrency Slot Lock across Detached Workers
# ---------------------------------------------------------------------------

async def _acquire_concurrency_slot(task_id: str) -> Path:
    while True:
        rec = _read_task_disk(task_id)
        if rec and rec.get("status") == "cancelled":
            raise asyncio.CancelledError("Task cancelled while queued")

        for idx in range(MAX_CONCURRENT_TASKS):
            slot_path = SLOTS_DIR / f"slot-{idx}.json"
            if slot_path.exists():
                try:
                    holder = json.loads(slot_path.read_text(encoding="utf-8"))
                    holder_pid = int(holder.get("pid") or 0)
                    if not _pid_is_alive(holder_pid):
                        slot_path.unlink(missing_ok=True)
                except Exception:
                    slot_path.unlink(missing_ok=True)

            try:
                fd = os.open(str(slot_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as fp:
                    json.dump({"task_id": task_id, "pid": os.getpid(), "acquired_at": time.time()}, fp)
                return slot_path
            except FileExistsError:
                continue

        await asyncio.sleep(2.0)


# ---------------------------------------------------------------------------
# Subprocess & Detached Worker Execution Engine
# ---------------------------------------------------------------------------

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


async def _collect_git_summary(workdir: str) -> tuple[str, list[str]]:
    rc, status = await _run_shell_capture(["git", "status", "--porcelain"], cwd=workdir, timeout=15)
    if rc != 0:
        return "", []
    touched: list[str] = []
    for line in status.splitlines():
        if len(line) > 3:
            path_part = line[3:].strip().split(" -> ")[-1].strip('"')
            touched.append(path_part)
    _, diff_stat = await _run_shell_capture(["git", "diff", "--stat"], cwd=workdir, timeout=15)
    parts = []
    if status.strip():
        parts.append("git status --short:\n" + status.strip())
    if diff_stat.strip():
        parts.append("git diff --stat:\n" + diff_stat.strip())
    return "\n\n".join(parts), touched


def _check_scope_drift(touched_files: list[str], allowed_scope: list[str]) -> list[str]:
    if not allowed_scope:
        return []
    out_of_scope: list[str] = []
    for f in touched_files:
        matched = any(
            f == pat or f.startswith(pat.rstrip("/") + "/") or fnmatch.fnmatch(f, pat)
            for pat in allowed_scope
        )
        if not matched:
            out_of_scope.append(f)
    return out_of_scope


async def _watchdog_loop(rec_id: str, log_file: Path, interval_sec: int, stop_evt: asyncio.Event) -> None:
    last_bytes = log_file.stat().st_size if log_file.exists() else 0
    while not stop_evt.is_set():
        try:
            await asyncio.wait_for(stop_evt.wait(), timeout=interval_sec)
            break
        except asyncio.TimeoutError:
            pass

        rec = _read_task_disk(rec_id)
        if not rec or rec.get("status") in TERMINAL_STATUSES:
            break

        cur_bytes = log_file.stat().st_size if log_file.exists() else 0
        delta = cur_bytes - last_bytes
        last_bytes = cur_bytes

        _, touched = await _collect_git_summary(rec["effective_workdir"])
        out_of_scope = _check_scope_drift(touched, rec.get("allowed_scope") or [])

        if out_of_scope:
            verdict = "drifting"
            note = f"Out-of-scope edits: {', '.join(out_of_scope[:3])}"
        elif delta <= 0:
            verdict = "stalled"
            note = f"No new log output in last {interval_sec}s"
        else:
            verdict = "advancing"
            note = f"+{delta}B log, {len(touched)} file(s) touched"

        rec["last_heartbeat"] = {
            "at": _iso_utc(),
            "verdict": verdict,
            "log_bytes": cur_bytes,
            "touched_files": touched[:20],
            "out_of_scope_files": out_of_scope[:20],
            "note": note,
        }
        _write_task_disk(rec, refresh_board=True)


async def _run_dsh_once(rec: dict[str, Any], prompt: str, log_fp: Any) -> tuple[int, str, str]:
    cmd = [
        "dsh",
        "--profile",
        "headless",
        "--permission-mode",
        rec["permission_mode"],
        "--approval-policy",
        "never",
    ]
    if rec.get("session_id"):
        cmd.extend(["--session-id", rec["session_id"]])
    for d in rec.get("add_dirs") or []:
        cmd.extend(["--add-dir", d])
    cmd.append("-")

    log_fp.write(f"\n=== [Attempt {rec['attempts']}] CMD: {' '.join(cmd)} (cwd={rec['effective_workdir']}) ===\n")
    log_fp.flush()

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        cwd=rec["effective_workdir"],
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    rec["dsh_pid"] = proc.pid
    _write_task_disk(rec, refresh_board=True)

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
            log_fp.write(f"[{label}] " + _redact(chunk.decode("utf-8", errors="replace")))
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
            timeout=int(rec["timeout_sec"]),
        )
    except asyncio.TimeoutError:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except ProcessLookupError:
            pass
        rec["dsh_pid"] = None
        return 124, "", f"dsh timed out after {rec['timeout_sec']}s"
    finally:
        rec["dsh_pid"] = None

    stdout_text = b"".join(stdout_chunks).decode("utf-8", errors="replace")
    stderr_text = b"".join(stderr_chunks).decode("utf-8", errors="replace")

    if not rec.get("session_id"):
        m = re.search(r"(session-[A-Za-z0-9_-]{6,})", stderr_text + "\n" + stdout_text)
        if m:
            rec["session_id"] = m.group(1)

    return proc.returncode or 0, stdout_text, stderr_text


async def _run_detached_worker(task_id: str) -> None:
    """Entry point for `server.py --run-worker <task_id>` running in an independent session."""
    signal.signal(signal.SIGHUP, signal.SIG_IGN)

    rec = _read_task_disk(task_id)
    if not rec or rec.get("status") == "cancelled":
        return

    rec["runner_pid"] = os.getpid()
    _write_task_disk(rec, refresh_board=True)

    slot_path: Path | None = None
    stop_wd = asyncio.Event()
    wd_task: asyncio.Task[None] | None = None
    log_file = Path(rec["log_file"])

    try:
        slot_path = await _acquire_concurrency_slot(task_id)
        rec = _read_task_disk(task_id) or rec
        if rec.get("status") == "cancelled":
            return

        rec["started_at"] = time.time()
        rec["status"] = "running"
        _write_task_disk(rec, refresh_board=True)

        wd_task = asyncio.create_task(
            _watchdog_loop(task_id, log_file, int(rec.get("watchdog_interval_sec") or DEFAULT_WATCHDOG_SEC), stop_wd)
        )

        with log_file.open("a", encoding="utf-8") as log_fp:
            if not os.environ.get("DEEPSEEK_API_KEY") and not (Path.home() / ".dsh" / ".credentials.yaml").exists():
                raise RuntimeError(
                    "DEEPSEEK_API_KEY is not set and ~/.dsh/.credentials.yaml was not found."
                )

            if rec.get("use_worktree"):
                wt_path, branch, extra_dirs = await _setup_worktree(rec["workdir"], task_id)
                rec["effective_workdir"] = wt_path
                rec["worktree_branch"] = branch
                add_dirs = list(rec.get("add_dirs") or [])
                for d in extra_dirs:
                    if d not in add_dirs:
                        add_dirs.append(d)
                rec["add_dirs"] = add_dirs
                _write_task_disk(rec, refresh_board=True)
                log_fp.write(f"=== Created git worktree: {wt_path} (branch: {branch}) ===\n")
                log_fp.flush()

            current_prompt = rec["task"] if DISABLE_WORKER_CONTRACT else (WORKER_EXECUTION_CONTRACT + rec["task"])
            verify_cmd = rec.get("verify_cmd") or ""
            max_attempts = 1 + (int(rec.get("max_verify_retries") or 0) if verify_cmd else 0)

            for attempt in range(1, max_attempts + 1):
                fresh = _read_task_disk(task_id)
                if fresh and fresh.get("status") == "cancelled":
                    return

                rec["attempts"] = attempt
                rec["status"] = "running" if attempt == 1 else "retrying"
                _write_task_disk(rec, refresh_board=True)

                rc, out, err = await _run_dsh_once(rec, current_prompt, log_fp)
                rec["return_code"] = rc
                rec["final_output"] = _truncate(out.strip(), 4000)

                fresh = _read_task_disk(task_id)
                if fresh and fresh.get("status") == "cancelled":
                    return

                if rc != 0:
                    rec["status"] = "failed"
                    rec["error"] = _truncate(err or out or f"dsh exited with code {rc}", 2000)
                    break

                if not verify_cmd:
                    rec["status"] = "completed"
                    break

                rec["status"] = "verifying"
                _write_task_disk(rec, refresh_board=True)
                log_fp.write(f"\n=== [Verify {attempt}] CMD: {verify_cmd} ===\n")
                log_fp.flush()
                v_rc, v_out = await _run_shell_capture(
                    verify_cmd, cwd=rec["effective_workdir"], shell=True, timeout=180
                )
                log_fp.write(_redact(v_out) + f"\n[Verify exit code: {v_rc}]\n")
                log_fp.flush()
                rec["verify_output"] = _truncate(v_out, 3000)

                if v_rc == 0:
                    rec["status"] = "completed"
                    break

                if attempt < max_attempts:
                    current_prompt = (
                        f"Your previous changes failed verification.\n"
                        f"Verification command: `{verify_cmd}` (exit code {v_rc})\n\n"
                        f"Verification output:\n```\n{_truncate(v_out, 3000)}\n```\n\n"
                        f"Original goal:\n{rec['task']}\n\n"
                        f"Fix the root cause without weakening or skipping tests, stay within scope, "
                        f"and reply concisely (Changes / Verification / Blockers)."
                    )
                else:
                    rec["status"] = "failed"
                    rec["error"] = f"Verification `{verify_cmd}` failed after {attempt} attempt(s) (exit code {v_rc})."

            git_sum, _ = await _collect_git_summary(rec["effective_workdir"])
            rec["git_summary"] = _truncate(git_sum, 2500)

    except asyncio.CancelledError:
        rec = _read_task_disk(task_id) or rec
        rec["status"] = "cancelled"
    except Exception as exc:
        rec = _read_task_disk(task_id) or rec
        rec["status"] = "failed"
        rec["error"] = _truncate(str(exc), 2000)
        with log_file.open("a", encoding="utf-8") as log_fp:
            log_fp.write(f"\n=== [EXCEPTION] {_redact(str(exc))} ===\n")
    finally:
        stop_wd.set()
        if wd_task:
            wd_task.cancel()
        if slot_path:
            slot_path.unlink(missing_ok=True)
        latest = _read_task_disk(task_id) or rec
        if latest.get("status") == "cancelled":
            rec["status"] = "cancelled"
        rec["dsh_pid"] = None
        rec["runner_pid"] = None
        rec["finished_at"] = time.time()
        _write_task_disk(rec, refresh_board=True)


def _serialize_task(rec: dict[str, Any], tail_lines: int = 30) -> dict[str, Any]:
    start_ts = float(rec.get("started_at") or rec.get("created_at") or time.time())
    end_ts = float(rec.get("finished_at") or time.time())
    elapsed = round(max(0.0, end_ts - start_ts), 1)

    log_tail = None
    status = rec.get("status", "unknown")
    log_path = Path(rec["log_file"]) if rec.get("log_file") else None
    if status in ("running", "verifying", "retrying", "failed") and tail_lines > 0 and log_path and log_path.exists():
        try:
            lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
            log_tail = _truncate("\n".join(lines[-tail_lines:]), 2000)
        except Exception:
            pass

    return {
        "task_id": rec["task_id"],
        "backend": rec.get("backend", "wsl2"),
        "caller_agent": rec.get("caller_agent") or None,
        "status": status,
        "attempts": rec.get("attempts", 0),
        "elapsed_sec": elapsed,
        "workdir": rec.get("effective_workdir"),
        "worktree_branch": rec.get("worktree_branch") or None,
        "session_id": rec.get("session_id") or None,
        "return_code": rec.get("return_code"),
        "last_heartbeat": rec.get("last_heartbeat"),
        "final_output": _truncate(rec.get("final_output") or "", 3500),
        "verify_output": _truncate(rec["verify_output"], 2000) if rec.get("verify_output") else None,
        "git_summary": _truncate(rec["git_summary"], 2000) if rec.get("git_summary") else None,
        "error": rec.get("error") or None,
        "log_file": rec.get("log_file"),
        "win_log_file": rec.get("win_log_file"),
        "board_file": str(BOARD_FILE),
        "log_tail": log_tail,
    }


# ---------------------------------------------------------------------------
# MCP Server Registration (only loaded when not in --run-worker mode)
# ---------------------------------------------------------------------------

def _build_mcp_server() -> Any:
    from mcp.server.mcpserver import MCPServer

    mcp = MCPServer("deepseek-harness")

    @mcp.tool()
    async def probe_environment(
        workdir: str,
        commands: list[str] | None = None,
    ) -> str:
        """
        Fast, zero-LLM-token preflight check of the Linux/WSL2 execution environment before
        dispatching tasks to DeepSeek Harness.
        """
        wd = Path(workdir).expanduser()
        if not wd.is_dir():
            return json.dumps(
                {"exists": False, "error": f"workdir does not exist in Linux/WSL2: {workdir}"},
                ensure_ascii=False,
            )

        resolved = wd.resolve()
        is_windows_mount = str(resolved).startswith("/mnt/")
        git_rc, _ = await _run_shell_capture(
            ["git", "rev-parse", "--is-inside-work-tree"], cwd=str(resolved), timeout=5
        )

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
                    "Do NOT tell DeepSeek to run tests via this venv in WSL2."
                )

        return json.dumps(
            {
                "exists": True,
                "workdir": str(resolved),
                "is_git_repo": git_rc == 0,
                "is_windows_mount": is_windows_mount,
                "max_concurrency": MAX_CONCURRENT_TASKS,
                "watchdog_interval_sec": DEFAULT_WATCHDOG_SEC,
                "persistent_tasks_dir": str(TASKS_DIR),
                "board_file": str(BOARD_FILE),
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
        allowed_scope: list[str] | None = None,
        caller_agent: str = "",
        session_id: str = "",
        timeout_sec: int = 600,
    ) -> str:
        """
        Submit an asynchronous, detached engineering task to DeepSeek Harness (`dsh --profile headless`).
        Survives even if the calling Main Agent crashes or hits quota limits; state & logs persist in
        `<HUB_ROOT>/tasks/` and `<HUB_ROOT>/SUBAGENT_TASKS.md` for any agent or human to inspect/adopt.
        """
        wd = Path(workdir).expanduser()
        if not wd.is_dir():
            return json.dumps({"error": f"workdir does not exist: {workdir}"}, ensure_ascii=False)

        task_id = f"dsh-{uuid.uuid4().hex[:8]}"
        log_file = TASKS_DIR / f"{task_id}.log"
        log_file.touch()
        resolved_wd = str(wd.resolve())

        rec: dict[str, Any] = {
            "schema": 1,
            "task_id": task_id,
            "backend": "wsl2",
            "caller_agent": caller_agent,
            "task": task,
            "workdir": resolved_wd,
            "effective_workdir": resolved_wd,
            "permission_mode": permission_mode,
            "verify_cmd": verify_cmd,
            "max_verify_retries": max(0, min(max_verify_retries, 5)),
            "use_worktree": use_worktree,
            "add_dirs": list(add_dirs or []),
            "allowed_scope": list(allowed_scope or []),
            "session_id": session_id,
            "timeout_sec": max(30, min(timeout_sec, 3600)),
            "watchdog_interval_sec": DEFAULT_WATCHDOG_SEC,
            "log_file": str(log_file),
            "win_log_file": _to_win_path_hint(str(log_file)),
            "status": "queued",
            "created_at": time.time(),
            "started_at": None,
            "finished_at": None,
            "updated_at": time.time(),
            "runner_pid": None,
            "dsh_pid": None,
            "attempts": 0,
            "return_code": None,
            "final_output": "",
            "verify_output": "",
            "git_summary": "",
            "error": "",
            "worktree_branch": "",
            "last_heartbeat": None,
        }
        _write_task_disk(rec, refresh_board=True)

        # Spawn independent detached supervisor process immune to BOTH MCP stdio closure
        # AND Windows WSL2 8-second distro idle termination (by holding a hidden Windows wsl.exe handle until exit)
        win_ps = Path("/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe")
        wsl_distro = os.environ.get("WSL_DISTRO_NAME", "Ubuntu-22.04")
        run_worker_sh = Path(__file__).resolve().parent / "run_worker.sh"
        if win_ps.exists() and run_worker_sh.exists():
            subprocess.Popen(
                [
                    str(win_ps),
                    "-NoProfile",
                    "-NonInteractive",
                    "-WindowStyle",
                    "Hidden",
                    "-Command",
                    f"Start-Process -FilePath 'wsl.exe' -WindowStyle Hidden -ArgumentList '-d','{wsl_distro}','--','{run_worker_sh}','{task_id}'",
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
                close_fds=True,
            )
            proc_pid = None
        else:
            proc = subprocess.Popen(
                [sys.executable, str(Path(__file__).resolve()), "--run-worker", task_id],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
                close_fds=True,
                env=os.environ.copy(),
            )
            proc_pid = proc.pid
            rec["runner_pid"] = proc_pid
            _write_task_disk(rec, refresh_board=True)

        return json.dumps(
            {
                "task_id": task_id,
                "backend": "wsl2",
                "status": rec["status"],
                "runner_pid": rec.get("runner_pid"),
                "workdir": resolved_wd,
                "use_worktree": use_worktree,
                "verify_cmd": verify_cmd or None,
                "log_file": str(log_file),
                "win_log_file": rec["win_log_file"],
                "board_file": str(BOARD_FILE),
                "hint": "Call wait_for_tasks([task_id]) or get_task_status(task_id). Even if this session exits, progress persists in SUBAGENT_TASKS.md.",
            },
            ensure_ascii=False,
            indent=2,
        )

    @mcp.tool()
    async def submit_dsh_batch(tasks: list[dict[str, Any]]) -> str:
        """
        Submit multiple DeepSeek Harness tasks (queued according to DSH_MCP_MAX_CONCURRENCY, default 1).
        Set `use_worktree: true` when multiple tasks edit the same git repository.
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
                allowed_scope=item.get("allowed_scope"),
                caller_agent=item.get("caller_agent", ""),
                session_id=item.get("session_id", ""),
                timeout_sec=item.get("timeout_sec", 600),
            )
            results.append(json.loads(res_str))
        return json.dumps({"submitted": results}, ensure_ascii=False, indent=2)

    @mcp.tool()
    async def get_task_status(task_id: str, tail_lines: int = 30) -> str:
        """Get persisted status, watchdog heartbeat, concise output, git diff, and recent log tail of any task (across sessions/agents)."""
        rec = _read_task_disk(task_id)
        if not rec:
            return json.dumps({"error": f"Unknown task_id: {task_id}"}, ensure_ascii=False)
        rec = _reconcile_record_liveness(rec)
        return json.dumps(_serialize_task(rec, tail_lines=tail_lines), ensure_ascii=False, indent=2)

    @mcp.tool()
    async def wait_for_tasks(task_ids: list[str], timeout_sec: int = 90) -> str:
        """
        Wait up to `timeout_sec` (default 90s) for tasks to finish, reading from persistent disk ledger.
        Works even for tasks originally submitted by another agent/session.
        """
        deadline = time.time() + max(5, min(timeout_sec, 180))

        while time.time() < deadline:
            pending = []
            for tid in task_ids:
                rec = _read_task_disk(tid)
                if rec:
                    rec = _reconcile_record_liveness(rec)
                    if rec.get("status") not in TERMINAL_STATUSES:
                        pending.append(tid)
            if not pending:
                break
            await asyncio.sleep(1.5)

        summaries = []
        still_running = []
        for tid in task_ids:
            rec = _read_task_disk(tid)
            if not rec:
                summaries.append({"task_id": tid, "error": "Unknown task_id"})
            else:
                rec = _reconcile_record_liveness(rec)
                summaries.append(_serialize_task(rec, tail_lines=20))
                if rec.get("status") not in TERMINAL_STATUSES:
                    still_running.append(tid)

        return json.dumps(
            {
                "all_done": len(still_running) == 0,
                "still_running": still_running,
                "board_file": str(BOARD_FILE),
                "tasks": summaries,
            },
            ensure_ascii=False,
            indent=2,
        )

    @mcp.tool()
    async def cancel_task(task_id: str) -> str:
        """Cancel a queued or running DeepSeek Harness task and terminate its detached worker & dsh process group."""
        rec = _read_task_disk(task_id)
        if not rec:
            return json.dumps({"error": f"Unknown task_id: {task_id}"}, ensure_ascii=False)

        rec["status"] = "cancelled"
        rec["finished_at"] = time.time()
        dsh_pid = rec.get("dsh_pid")
        runner_pid = rec.get("runner_pid")
        _write_task_disk(rec, refresh_board=True)

        if rec.get("backend") == "wsl2":
            for pid in (dsh_pid, runner_pid):
                if pid:
                    try:
                        os.killpg(os.getpgid(int(pid)), signal.SIGKILL)
                    except Exception:
                        try:
                            os.kill(int(pid), signal.SIGKILL)
                        except Exception:
                            pass

        return json.dumps({"task_id": task_id, "status": "cancelled"}, ensure_ascii=False)

    @mcp.tool()
    async def list_tasks(limit: int = 20) -> str:
        """List recent DeepSeek Harness tasks from the shared persistent ledger (across both WSL2 & Windows and across all agents)."""
        items = _load_all_tasks(limit=max(1, min(limit, 100)), reconcile=True)
        return json.dumps(
            {
                "board_file": str(BOARD_FILE),
                "tasks": [
                    {
                        "task_id": r["task_id"],
                        "backend": r.get("backend", "wsl2"),
                        "caller_agent": r.get("caller_agent") or None,
                        "status": r.get("status"),
                        "workdir": r.get("effective_workdir"),
                        "attempts": r.get("attempts", 0),
                        "last_heartbeat": r.get("last_heartbeat"),
                        "elapsed_sec": round(
                            max(
                                0.0,
                                float(r.get("finished_at") or time.time())
                                - float(r.get("started_at") or r.get("created_at") or time.time()),
                            ),
                            1,
                        ),
                        "task_preview": _redact((r.get("task") or "")[:120]),
                    }
                    for r in items
                ],
            },
            ensure_ascii=False,
            indent=2,
        )

    return mcp


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--run-worker":
        asyncio.run(_run_detached_worker(sys.argv[2]))
    else:
        server = _build_mcp_server()
        server.run(transport="stdio")
