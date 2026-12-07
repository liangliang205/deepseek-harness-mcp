import asyncio
import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch


class ServerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {
            "DSH_MCP_HUB_DIR": str(self.root),
            "DSH_MCP_TASKS_DIR": str(self.root / "tasks"),
            "DSH_MCP_WORKTREE_DIR": str(self.root / "worktrees"),
            "DSH_MCP_MAX_CONCURRENCY": "1",
            "DEEPSEEK_API_KEY": "offline-test-placeholder",
        }))
        spec = importlib.util.spec_from_file_location(
            "server_under_test", Path(__file__).resolve().parents[1] / "server.py"
        )
        self.server = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.server)

    def test_redaction(self):
        for prefix, length in [("sk-", 32), ("ghp_", 36), ("Bearer ", 28)]:
            with self.subTest(prefix=prefix):
                self.assertEqual(self.server._redact("before " + prefix + "X" * length + " after"),
                                 "before [REDACTED] after")

    def test_task_disk_and_board(self):
        record = {"task_id": "dsh-offline", "status": "completed",
                  "task": "offline task", "final_output": "verified"}
        self.server._write_task_disk(record)
        self.assertEqual(self.server._read_task_disk(record["task_id"]), record)
        self.assertIsNone(self.server._read_task_disk("dsh-missing"))
        board = (self.root / "SUBAGENT_TASKS.md").read_text(encoding="utf-8")
        for value in ("dsh-offline", "completed", "offline task", "verified"):
            self.assertIn(value, board)

    async def test_slot_limit_and_reuse(self):
        first = await self.server._acquire_concurrency_slot("dsh-first")
        queued = asyncio.create_task(self.server._acquire_concurrency_slot("dsh-second"))
        try:
            await asyncio.sleep(0)
            self.assertFalse(queued.done())
            self.assertEqual(json.loads(first.read_text())["task_id"], "dsh-first")
        finally:
            queued.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await queued
            first.unlink()
        second = await self.server._acquire_concurrency_slot("dsh-second")
        self.assertEqual(second, first)
        self.assertEqual(json.loads(second.read_text())["task_id"], "dsh-second")

    def test_scope_drift(self):
        touched = ["src/main.py", "src-other/main.py", "tests/test_main.py", "README.md"]
        self.assertEqual(self.server._check_scope_drift(touched, ["src/", "tests/test_*.py"]),
                         ["src-other/main.py", "README.md"])
        self.assertEqual(self.server._check_scope_drift(touched, []), [])

    async def test_probe_environment(self):
        mcp = self.server._build_mcp_server()
        with patch.object(self.server, "_run_shell_capture", new_callable=AsyncMock) as capture:
            missing = await mcp.call_tool("probe_environment", {"workdir": str(self.root / "missing")})
            self.assertFalse(json.loads(missing.content[0].text)["exists"])
            capture.assert_not_awaited()
            (self.root / "pyproject.toml").touch()
            (self.root / ".venv" / "Scripts").mkdir(parents=True)
            (self.root / ".venv" / "Scripts" / "python.exe").touch()
            capture.return_value = (0, "true")
            result = await mcp.call_tool("probe_environment", {"workdir": str(self.root),
                                                               "commands": ["offline-missing-command"]})
            capture.assert_awaited_once_with(["git", "rev-parse", "--is-inside-work-tree"],
                                            cwd=str(self.root), timeout=5)
        data = json.loads(result.content[0].text)
        self.assertTrue(data["is_git_repo"])
        self.assertEqual(data["project_markers"], ["pyproject.toml"])
        self.assertEqual(data["missing_requested_tools"], ["offline-missing-command"])
        self.assertTrue(data["venvs"][".venv"]["windows_only"])

    async def test_verify_retries_and_releases_slot(self):
        for second_exit, final_status in [(0, "completed"), (1, "failed")]:
            with self.subTest(final_status=final_status):
                task_id = "dsh-" + final_status
                self.server._write_task_disk({
                    "task_id": task_id, "status": "queued", "task": "offline work",
                    "log_file": str(self.root / (task_id + ".log")),
                    "effective_workdir": str(self.root), "verify_cmd": "offline-verify",
                    "max_verify_retries": 1,
                })
                transitions = []

                async def run_worker(rec, prompt, log):
                    transitions.append(rec["status"])
                    if rec["attempts"] == 2:
                        self.assertIn("first failure", prompt)
                    return 0, "mock worker result", ""

                async def spawn_verify(*args, **kwargs):
                    transitions.append(self.server._read_task_disk(task_id)["status"])
                    exit_code, output = next(results)
                    return SimpleNamespace(
                        returncode=exit_code,
                        communicate=AsyncMock(return_value=(output.encode(), None)),
                    )

                results = iter([(1, "first failure"), (second_exit, "second verification")])
                with (
                    patch.object(self.server, "_run_dsh_once", side_effect=run_worker),
                    patch.object(asyncio, "create_subprocess_shell", side_effect=spawn_verify) as spawn,
                    patch.object(self.server, "_collect_git_summary", return_value=("", [])),
                    patch.object(self.server, "_watchdog_loop", new_callable=AsyncMock),
                    patch.object(self.server.signal, "signal"),
                ):
                    await self.server._run_detached_worker(task_id)
                    self.assertEqual(spawn.await_count, 2)
                    spawn.assert_awaited_with(
                        "offline-verify", cwd=str(self.root), stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.STDOUT, start_new_session=True,
                    )
                self.assertEqual(transitions, ["running", "verifying", "retrying", "verifying"])
                record = self.server._read_task_disk(task_id)
                self.assertEqual(record["status"], final_status)
                self.assertEqual(record["attempts"], 2)
                self.assertEqual(record["verify_output"], "second verification")
                self.assertIsNone(record["runner_pid"])
                self.assertEqual(list(self.server.SLOTS_DIR.iterdir()), [])
