import json
import os
import pwd
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import nbformat
from watchdog.observers import Observer

from submission_bridge import __main__ as bridge
from submission_bridge import file_worker


class BridgeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.inbound = self.root / "inbound"
        self.inbound.mkdir()
        self.account = pwd.getpwuid(os.getuid())
        self.db = sqlite3.connect(":memory:")
        bridge.initialize_database(self.db)
        self.addCleanup(self.db.close)
        self.timestamp = "2026-01-01 12:00:00.000000 UTC"

    def submission(self, timestamp=None, nonce="abcdefghijkl", complete=True):
        timestamp = timestamp or self.timestamp
        name = f"{self.account.pw_name}+Assignment1+{timestamp}+{nonce}"
        path = self.inbound / name
        path.mkdir()
        nb = nbformat.v4.new_notebook(cells=[
            nbformat.v4.new_code_cell("print('hello')", outputs=[
                nbformat.v4.new_output("stream", name="stdout", text="old output")
            ])
        ])
        (path / "work.ipynb").write_text(nbformat.writes(nb), encoding="utf-8")
        (path / "timestamp.txt").write_text(timestamp, encoding="utf-8")
        if complete:
            (path / "submission_secret.txt").write_text("a" * 128, encoding="utf-8")
        return name, path

    def test_waits_for_completion_and_captures_each_version_without_outputs(self):
        first, _ = self.submission()
        second, path = self.submission("2026-01-01 12:00:01.000000 UTC", complete=False)
        bridge.discover(self.db, str(self.inbound))
        rows = self.db.execute("SELECT name, notebooks FROM attempts").fetchall()
        self.assertEqual([row[0] for row in rows], [first])
        self.assertEqual(json.loads(rows[0][1])["work.ipynb"], [
            {"cell_type": "code", "source": "print('hello')"}
        ])
        (path / "submission_secret.txt").write_text("a" * 128, encoding="utf-8")
        bridge.discover(self.db, str(self.inbound))
        bridge.discover(self.db, str(self.inbound))
        self.assertEqual(self.db.execute("SELECT count(*) FROM attempts").fetchone()[0], 2)
        self.assertTrue(self.db.execute("SELECT 1 FROM attempts WHERE name = ?", (second,)).fetchone())

    def test_delivery_retry_does_not_repeat_feedback_or_model_call(self):
        name, _ = self.submission()
        bridge.discover(self.db, str(self.inbound))
        home = self.root / "home"
        target = home / "course" / "Assignment1"
        target.mkdir(parents=True)
        nb = nbformat.v4.new_notebook(cells=[nbformat.v4.new_code_cell("new local edit")])
        (target / "work.ipynb").write_text(nbformat.writes(nb), encoding="utf-8")
        self.db.execute("UPDATE attempts SET home = ?", (str(home),))
        self.db.commit()
        account = SimpleNamespace(
            pw_uid=self.account.pw_uid, pw_gid=self.account.pw_gid, pw_dir=str(home)
        )
        config = {"assignment_path": "course/{assignment}"}
        with patch.object(bridge, "student_account", return_value=account), \
             patch.object(bridge, "request_feedback", return_value="Useful feedback") as request:
            bridge.process_pending(self.db, config, "key")
            self.db.execute("UPDATE attempts SET completed = 0 WHERE name = ?", (name,))
            self.db.commit()
            bridge.process_pending(self.db, config, "key")
        result = nbformat.read(target / "work.ipynb", as_version=4)
        self.assertEqual([cell.source for cell in result.cells], ["new local edit", "Useful feedback"])
        self.assertEqual(request.call_count, 1)

    def test_failed_older_attempt_blocks_newer_attempt(self):
        self.submission()
        self.submission("2026-01-01 12:00:01.000000 UTC")
        bridge.discover(self.db, str(self.inbound))
        with patch.object(bridge, "request_feedback", side_effect=RuntimeError("unavailable")) as request:
            with self.assertLogs("submission_bridge", level="ERROR"):
                bridge.process_pending(self.db, {"assignment_path": "{assignment}"}, "key")
        self.assertEqual(request.call_count, 1)
        self.assertEqual(self.db.execute("SELECT sum(completed) FROM attempts").fetchone()[0], 0)

    def test_rejects_submission_and_destination_symlinks(self):
        _, path = self.submission()
        (path / "link").symlink_to(self.root, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "Symlink"):
            file_worker.snapshot(str(path), self.timestamp)
        home = self.root / "home"
        home.mkdir()
        (home / "linked").symlink_to(path, target_is_directory=True)
        with self.assertRaises(OSError):
            file_worker.deliver(str(home), "linked", "work.ipynb", "attempt", "feedback")

    def test_rejects_traversal_in_destination(self):
        with self.assertRaises(ValueError):
            file_worker.deliver(str(self.root), "../other", "work.ipynb", "attempt", "feedback")

    def test_refuses_to_replace_read_only_notebook(self):
        home = self.root / "home"
        target = home / "Assignment1"
        target.mkdir(parents=True)
        notebook = target / "work.ipynb"
        notebook.write_text(nbformat.writes(nbformat.v4.new_notebook()), encoding="utf-8")
        notebook.chmod(0o444)
        with self.assertRaisesRegex(PermissionError, "read-only"):
            file_worker.deliver(str(home), "Assignment1", "work.ipynb", "attempt", "feedback")

    def test_only_one_bridge_can_process_a_database(self):
        database = str(self.root / "state.sqlite3")
        fd = bridge.lock_database(database)
        self.addCleanup(os.close, fd)
        with self.assertRaisesRegex(RuntimeError, "already using"):
            bridge.lock_database(database)

    def test_filesystem_event_wakes_watcher(self):
        wake = threading.Event()
        observer = Observer()
        observer.schedule(bridge.WakeOnEvent(wake), str(self.inbound), recursive=True)
        observer.start()
        self.addCleanup(observer.join)
        self.addCleanup(observer.stop)
        (self.inbound / "new-submission").mkdir()
        self.assertTrue(wake.wait(5))

    def test_request_contains_only_source_and_uses_configured_model(self):
        class Response:
            status_code = 200

            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

            def iter_content(self, size):
                yield b'{"choices":[{"message":{"content":"feedback"}}]}'

        config = {
            "open_webui_url": "https://example.test",
            "models": {"Assignment1": "course-model"},
        }
        cells = [{"cell_type": "code", "source": "print(1)"}]
        with patch.object(bridge.requests, "post", return_value=Response()) as post:
            result = bridge.request_feedback(config, "secret", "Assignment1", "work.ipynb", cells)
        self.assertEqual(result, "feedback")
        self.assertEqual(post.call_args.args[0], "https://example.test/api/chat/completions")
        payload = post.call_args.kwargs["json"]
        self.assertEqual(payload["model"], "course-model")
        self.assertEqual(json.loads(payload["messages"][1]["content"])["cells"], cells)
        self.assertFalse(post.call_args.kwargs["allow_redirects"])


if __name__ == "__main__":
    unittest.main()
