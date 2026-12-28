import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import typer


class ProjectQueueTests(unittest.TestCase):
    def test_discovers_source_but_not_generated_or_private_files(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "project"
            for name in (
                "src\\main.ts",
                "node_modules\\dependency.js",
                ".backup\\old.py",
                ".env",
                "public\\photo.jpg",
                "src\\empty.py",
            ):
                file = root / name
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_text("" if name.endswith("empty.py") else "content", encoding="utf-8")
            found = typer.project_snippets([str(root)])
            self.assertEqual([Path(item["source"]).name for item in found], ["main.ts"])
            self.assertEqual(Path(found[0]["file"]), Path("projects", "project", "src", "main.ts"))

    def test_preview_preserves_existing_workspace(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "example.py"
            source.write_text("print('hello')\n", encoding="utf-8")
            project = root / "project"
            project.mkdir()
            (project / "app.js").write_text("hello();\n", encoding="utf-8")
            workspace = root / "workspace"
            workspace.mkdir()
            marker = workspace / "existing.txt"
            marker.write_text("keep me", encoding="utf-8")
            cfg = typer.load_config(typer.ROOT / "config.json")
            cfg["workspace"] = str(workspace)
            cfg["projects"] = [str(project)]
            cfg["snippets"] = [{"source": str(source), "file": "example.py"}]
            config_file = root / "config.json"
            config_file.write_text(json.dumps(cfg), encoding="utf-8")
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(typer.main([str(config_file), "--preview"]), 0)
            self.assertEqual(marker.read_text(encoding="utf-8"), "keep me")
            self.assertFalse((workspace / "example.py").exists())

    def test_run_submits_files_individually_without_clearing_workspace(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "example.py"
            source.write_text("first\n", encoding="utf-8")
            project = root / "project"
            project.mkdir()
            (project / "app.js").write_text("second\n", encoding="utf-8")
            workspace = root / "workspace"
            workspace.mkdir()
            marker = workspace / "existing.txt"
            marker.write_text("keep me", encoding="utf-8")
            cfg = typer.load_config(typer.ROOT / "config.json")
            cfg["workspace"] = str(workspace)
            cfg["projects"] = [str(project)]
            cfg["snippets"] = [{"source": str(source), "file": "example.py"}]
            cfg["mouse"]["enabled"] = False
            config_file = root / "config.json"
            config_file.write_text(json.dumps(cfg), encoding="utf-8")
            job_dir = root / "jobs"
            jobs = []
            with (
                mock.patch.multiple(
                    typer,
                    JOB_DIR=job_dir,
                    JOB_FILE=job_dir / "job.json",
                    STATUS_FILE=job_dir / "status.json",
                    STOP_FILE=job_dir / "stop.flag",
                    MOUSE_READY_FILE=job_dir / "mouse-ready.json",
                ),
                mock.patch.object(typer, "find_editor", return_value=root / "editor.exe"),
                mock.patch.object(typer, "spawn") as spawn,
                mock.patch.object(
                    typer, "wait_for_job",
                    side_effect=lambda job, timeout, editor_process=None: (
                        jobs.append(job) or ("done", "")
                    ),
                ),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                self.assertEqual(typer.main([str(config_file)]), 0)
            self.assertEqual(len(jobs), 2)
            self.assertEqual([len(job["steps"]) for job in jobs], [1, 1])
            self.assertEqual((jobs[0]["mouseMinMs"], jobs[0]["mouseMaxMs"]), (7000, 10000))
            self.assertEqual(len({job["id"] for job in jobs}), 2)
            spawn.assert_called_once()
            launch_args = spawn.call_args.args[1]
            self.assertIn(f"--user-data-dir={job_dir / 'editor-profile'}", launch_args)
            self.assertEqual(marker.read_text(encoding="utf-8"), "keep me")
            self.assertEqual(source.read_text(encoding="utf-8"), "first\n")

    def test_loop_restarts_until_interrupted(self):
        codes = iter([0, 1, 130])
        sessions = []
        with (
            mock.patch.object(
                typer,
                "_run_once",
                side_effect=lambda args, session: sessions.append(session) or next(codes),
            ),
            mock.patch.object(typer.time, "sleep") as sleep,
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            self.assertEqual(typer.main(["config.json", "--loop"]), 130)
        self.assertEqual(len(sessions), 3)
        self.assertIs(sessions[0], sessions[1])
        self.assertEqual(sleep.call_count, 2)

    def test_preview_never_loops(self):
        with mock.patch.object(typer, "_run_once", return_value=0) as run_once:
            self.assertEqual(typer.main(["config.json", "--loop", "--preview"]), 0)
        run_once.assert_called_once()

    def test_editor_update_error_is_reported_without_waiting_for_job_timeout(self):
        with tempfile.TemporaryDirectory() as temporary:
            log_dir = Path(temporary)
            (log_dir / "editor.log").write_text(
                "Error: Code is currently being updated. Please wait for the update to complete before launching.",
                encoding="utf-8",
            )
            process = mock.Mock()
            process.poll.return_value = 1
            with (
                mock.patch.object(typer, "JOB_DIR", log_dir),
                mock.patch.object(typer, "read_status", return_value=None),
            ):
                state, message = typer.wait_for_job({"id": "test"}, 600, process)
            self.assertEqual(state, "startup_error")
            self.assertIn("currently being updated", message)


if __name__ == "__main__":
    unittest.main()
