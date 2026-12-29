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


def notebook_response(source="updated notebook"):
    return nbformat.writes(nbformat.v4.new_notebook(cells=[nbformat.v4.new_markdown_cell(source)]))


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

    def test_delivery_replaces_working_notebook_and_retry_does_not_repeat_model_call(self):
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
        config = {
            "assignment_path": "course/{assignment}",
            "students": {self.account.pw_name: {"api_key_file": "key"}},
            "models": {"Assignment1": "model"},
        }
        response = notebook_response()
        with patch.object(bridge, "student_account", return_value=account), \
             patch.object(bridge, "load_key", return_value="key"), \
             patch.object(bridge, "conversation", return_value={}), \
             patch.object(bridge, "save_turn"), \
             patch.object(bridge, "request_notebook", return_value=response) as request:
            bridge.process_pending(self.db, config)
            self.assertEqual((target / "work.ipynb").read_text(encoding="utf-8"), response)
            later_edit = notebook_response("edit after delivery")
            (target / "work.ipynb").write_text(later_edit, encoding="utf-8")
            self.db.execute("UPDATE attempts SET completed = 0 WHERE name = ?", (name,))
            self.db.commit()
            bridge.process_pending(self.db, config)
        result = nbformat.read(target / "work.ipynb", as_version=4)
        self.assertEqual([cell.source for cell in result.cells], ["edit after delivery"])
        self.assertEqual(request.call_count, 1)

    def test_failed_older_attempt_blocks_newer_attempt(self):
        self.submission()
        self.submission("2026-01-01 12:00:01.000000 UTC")
        bridge.discover(self.db, str(self.inbound))
        config = {
            "assignment_path": "{assignment}",
            "students": {self.account.pw_name: {"api_key_file": "key"}},
        }
        with patch.object(bridge, "load_key", return_value="key"), \
             patch.object(bridge, "conversation", return_value={}), \
             patch.object(bridge, "request_notebook", side_effect=RuntimeError("unavailable")) as request:
            with self.assertLogs("submission_bridge", level="ERROR"):
                bridge.process_pending(self.db, config)
        self.assertEqual(request.call_count, 1)
        self.assertEqual(self.db.execute("SELECT sum(completed) FROM attempts").fetchone()[0], 0)

    def test_partial_delivery_retry_does_not_replace_first_notebook_again(self):
        name, _ = self.submission()
        bridge.discover(self.db, str(self.inbound))
        cells = [{"cell_type": "code", "source": "print(1)"}]
        self.db.execute("UPDATE attempts SET notebooks = ? WHERE name = ?", (
            json.dumps({"first.ipynb": cells, "second.ipynb": cells}), name,
        ))
        self.db.commit()
        config = {
            "assignment_path": "{assignment}",
            "students": {self.account.pw_name: {"api_key_file": "key"}},
            "models": {"Assignment1": "model"},
        }
        with patch.object(bridge, "load_key", return_value="key"), \
             patch.object(bridge, "conversation", return_value={}), \
             patch.object(bridge, "save_turn"), \
             patch.object(bridge, "request_notebook", side_effect=[
                 notebook_response("first"), RuntimeError("unavailable"), notebook_response("second")
             ]), patch.object(bridge, "run_worker") as worker:
            with self.assertLogs("submission_bridge", level="ERROR"):
                bridge.process_pending(self.db, config)
            bridge.process_pending(self.db, config)
        self.assertEqual([call.args[1]["notebook"] for call in worker.call_args_list],
                         ["first.ipynb", "second.ipynb"])

    def test_rejects_submission_and_destination_symlinks(self):
        _, path = self.submission()
        (path / "link").symlink_to(self.root, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "Symlink"):
            file_worker.snapshot(str(path), self.timestamp)
        home = self.root / "home"
        home.mkdir()
        (home / "linked").symlink_to(path, target_is_directory=True)
        with self.assertRaises(OSError):
            file_worker.deliver(str(home), "linked", "work.ipynb", notebook_response())

    def test_rejects_traversal_in_destination(self):
        with self.assertRaises(ValueError):
            file_worker.deliver(str(self.root), "../other", "work.ipynb", notebook_response())

    def test_refuses_to_replace_read_only_notebook(self):
        home = self.root / "home"
        target = home / "Assignment1"
        target.mkdir(parents=True)
        notebook = target / "work.ipynb"
        notebook.write_text(nbformat.writes(nbformat.v4.new_notebook()), encoding="utf-8")
        notebook.chmod(0o444)
        with self.assertRaisesRegex(PermissionError, "read-only"):
            file_worker.deliver(str(home), "Assignment1", "work.ipynb", notebook_response())

    def test_invalid_model_notebook_never_replaces_working_notebook(self):
        home = self.root / "home"
        target = home / "Assignment1"
        target.mkdir(parents=True)
        path = target / "work.ipynb"
        original = notebook_response("student work")
        path.write_text(original, encoding="utf-8")
        for invalid in ("not JSON", '{"cells": []}', "```json\n" + original + "\n```"):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "invalid notebook"):
                file_worker.deliver(str(home), "Assignment1", "work.ipynb", invalid)
            self.assertEqual(path.read_text(encoding="utf-8"), original)

    def test_oversized_model_notebook_never_replaces_working_notebook(self):
        home = self.root / "home"
        target = home / "Assignment1"
        target.mkdir(parents=True)
        path = target / "work.ipynb"
        original = notebook_response("student work")
        path.write_text(original, encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "size limit"):
            file_worker.deliver(str(home), "Assignment1", "work.ipynb", "x" * 2_000_001)
        self.assertEqual(path.read_text(encoding="utf-8"), original)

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
        response = notebook_response()

        class Response:
            status_code = 200

            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

            def iter_content(self, size):
                yield json.dumps({"choices": [{"message": {"content": response}}]}).encode()

        config = {
            "open_webui_url": "https://example.test",
            "models": {"Assignment1": "course-model"},
        }
        cells = [{"cell_type": "code", "source": "print(1)"}]
        chat = {"chat": {"history": {"messages": {}, "currentId": None}}}
        with patch.object(bridge.requests, "request", return_value=Response()) as post:
            result = bridge.request_notebook(config, "secret", "Assignment1", cells, chat)
        self.assertEqual(result, response)
        self.assertEqual(post.call_args.args[:2], ("POST", "https://example.test/api/chat/completions"))
        payload = post.call_args.kwargs["json"]
        self.assertEqual(payload["model"], "course-model")
        self.assertEqual(payload["messages"], [{"role": "user", "content": json.dumps({"cells": cells})}])
        self.assertFalse(post.call_args.kwargs["allow_redirects"])

    def test_invalid_model_response_is_not_saved_for_delivery(self):
        name, _ = self.submission()
        bridge.discover(self.db, str(self.inbound))
        config = {
            "assignment_path": "{assignment}",
            "students": {self.account.pw_name: {"api_key_file": "key"}},
            "models": {"Assignment1": "model"},
        }
        chat = {"id": "chat-a", "chat": {"history": {"messages": {}, "currentId": None}}}
        with patch.object(bridge, "load_key", return_value="key"), \
             patch.object(bridge, "conversation", return_value=chat), \
             patch.object(bridge, "api_request", return_value={
                 "choices": [{"message": {"content": '{"cells": []}'}}]
             }), patch.object(bridge, "save_turn") as save, \
             patch.object(bridge, "run_worker") as worker:
            with self.assertLogs("submission_bridge", level="ERROR"):
                bridge.process_pending(self.db, config)
        self.assertEqual(self.db.execute("SELECT responses FROM attempts WHERE name = ?", (name,)).fetchone()[0], "{}")
        save.assert_not_called()
        worker.assert_not_called()

    def test_student_conversation_is_owned_and_reused(self):
        config = {"students": {"alice": {"user_id": "ow-alice"}, "bob": {"user_id": "ow-bob"}}}
        alice_chat = {"id": "chat-a", "user_id": "ow-alice"}
        bob_chat = {"id": "chat-b", "user_id": "ow-bob"}
        with patch.object(bridge, "api_request", side_effect=[alice_chat, bob_chat, alice_chat]) as api:
            bridge.conversation(self.db, config, "alice-key", "alice", "Assignment1")
            bridge.conversation(self.db, config, "bob-key", "bob", "Assignment1")
            bridge.conversation(self.db, config, "alice-key", "alice", "Assignment1")
        self.assertEqual(api.call_args_list[0].args[1], "alice-key")
        self.assertEqual(api.call_args_list[1].args[1], "bob-key")
        self.assertEqual(api.call_args_list[2].args[2:4], ("GET", "/api/v1/chats/chat-a"))

    def test_rejects_key_for_wrong_open_webui_user(self):
        config = {"students": {"alice": {"user_id": "ow-alice"}}}
        with patch.object(bridge, "api_request", side_effect=[{"id": "chat-b", "user_id": "ow-bob"}, True]):
            with self.assertRaisesRegex(ValueError, "does not belong"):
                bridge.conversation(self.db, config, "wrong-key", "alice", "Assignment1")
        self.assertEqual(self.db.execute("SELECT count(*) FROM conversations").fetchone()[0], 0)

    def test_rotated_key_must_belong_to_student_even_if_it_can_read_chat(self):
        config = {"students": {"alice": {"user_id": "ow-alice"}}}
        with patch.object(bridge, "api_request", return_value={"id": "chat-a", "user_id": "ow-alice"}):
            bridge.conversation(self.db, config, "alice-key", "alice", "Assignment1")
        with patch.object(bridge, "api_request", side_effect=[
            {"id": "probe", "user_id": "ow-admin"}, True,
        ]) as api:
            with self.assertRaisesRegex(ValueError, "does not belong"):
                bridge.conversation(self.db, config, "admin-key", "alice", "Assignment1")
        self.assertEqual(api.call_args_list[-1].args[2:4], ("DELETE", "/api/v1/chats/probe"))

    def test_rotated_student_key_is_verified_before_reading_existing_chat(self):
        config = {"students": {"alice": {"user_id": "ow-alice"}}}
        chat = {"id": "chat-a", "user_id": "ow-alice"}
        with patch.object(bridge, "api_request", return_value=chat):
            bridge.conversation(self.db, config, "old-key", "alice", "Assignment1")
        with patch.object(bridge, "api_request", side_effect=[
            {"id": "probe", "user_id": "ow-alice"}, True, chat, chat,
        ]) as api:
            bridge.conversation(self.db, config, "new-key", "alice", "Assignment1")
            bridge.conversation(self.db, config, "new-key", "alice", "Assignment1")
        self.assertEqual([call.args[2] for call in api.call_args_list], ["POST", "DELETE", "GET", "GET"])

    def test_save_turn_is_retry_safe_and_preserves_chat_history(self):
        chat = {"id": "chat-a", "user_id": "ow-alice", "chat": {"history": {
            "currentId": "previous",
            "messages": {"previous": {"id": "previous", "role": "assistant", "content": "old",
                                      "parentId": None, "childrenIds": []}},
        }}}
        def save(config, key, method, path, payload):
            history = payload["chat"]["history"]
            chat["chat"]["history"]["messages"].update(history["messages"])
            chat["chat"]["history"]["currentId"] = history["currentId"]
            return chat

        cells = [{"cell_type": "code", "source": "print(1)"}]
        with patch.object(bridge, "api_request", side_effect=save) as api:
            bridge.save_turn({}, "key", chat, "attempt", "work.ipynb", cells, "feedback", "model")
            bridge.save_turn({}, "key", chat, "attempt", "work.ipynb", cells, "feedback", "model")
        self.assertEqual(api.call_count, 1)
        messages = bridge.conversation_messages(chat)
        self.assertEqual([message["content"] for message in messages],
                         ["old", json.dumps({"cells": cells}), "feedback"])

    def test_retry_accepts_an_earlier_turn_in_the_current_conversation(self):
        chat = {"id": "chat-a", "user_id": "ow-alice", "chat": {"history": {
            "currentId": None, "messages": {},
        }}}
        def save(config, key, method, path, payload):
            history = payload["chat"]["history"]
            chat["chat"]["history"]["messages"].update(history["messages"])
            chat["chat"]["history"]["currentId"] = history["currentId"]
            return chat

        with patch.object(bridge, "api_request", side_effect=save) as api:
            bridge.save_turn({}, "key", chat, "attempt", "first.ipynb", [], "first", "model")
            bridge.save_turn({}, "key", chat, "attempt", "second.ipynb", [], "second", "model")
            bridge.save_turn({}, "key", chat, "attempt", "first.ipynb", [], "first", "model")
        self.assertEqual(api.call_count, 2)

    def test_upgrade_refuses_pending_shared_account_responses(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.execute("CREATE TABLE attempts (completed INTEGER, responses TEXT)")
        db.execute("INSERT INTO attempts VALUES (0, ?)", ('{"work.ipynb": "old feedback"}',))
        with self.assertRaisesRegex(ValueError, "previous bridge"):
            bridge.initialize_database(db)

    def test_upgrade_refuses_pending_markdown_feedback_even_with_conversations(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.execute("CREATE TABLE attempts (completed INTEGER, responses TEXT)")
        db.execute("CREATE TABLE conversations (student TEXT)")
        db.execute("INSERT INTO attempts VALUES (0, ?)", ('{"work.ipynb": "old feedback"}',))
        with self.assertRaisesRegex(ValueError, "previous bridge"):
            bridge.initialize_database(db)

    def test_upgrade_preserves_existing_attempts_and_conversations(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.execute("""CREATE TABLE attempts (
            name TEXT PRIMARY KEY, completed INTEGER, responses TEXT
        )""")
        db.execute("""CREATE TABLE conversations (
            student TEXT, assignment TEXT, user_id TEXT, chat_id TEXT, key_digest TEXT,
            PRIMARY KEY (student, assignment)
        )""")
        db.execute("INSERT INTO attempts VALUES ('pending', 0, '{}')")
        db.execute("INSERT INTO conversations VALUES ('alice', 'Assignment1', 'user-a', 'chat-a', 'digest')")
        bridge.initialize_database(db)
        self.assertEqual(db.execute("SELECT delivered FROM attempts").fetchone()[0], "[]")
        self.assertEqual(db.execute("SELECT chat_id FROM conversations").fetchone()[0], "chat-a")
        bridge.initialize_database(db)

    def test_multi_student_chat_retry_and_follow_up(self):
        config = {
            "assignment_path": "{assignment}",
            "models": {"Assignment1": "model"},
            "students": {
                "alice": {"user_id": "ow-alice", "api_key_file": "alice-key"},
                "bob": {"user_id": "ow-bob", "api_key_file": "bob-key"},
            },
        }
        account = SimpleNamespace(pw_uid=42, pw_gid=42, pw_dir="/home/student")
        for student in ("alice", "bob"):
            self.db.execute(
                "INSERT INTO attempts (name, student, assignment, timestamp, uid, home, notebooks) "
                "VALUES (?, ?, 'Assignment1', '1', 42, '/home/student', ?)",
                (student + "-attempt", student, json.dumps({"work.ipynb": [
                    {"cell_type": "code", "source": student + " source"}
                ]})),
            )
        self.db.commit()
        chats = {}
        completions = []
        lost_update = [True]

        def fake_api(config, key, method, path, payload=None):
            owner = {"alice-key": "ow-alice", "bob-key": "ow-bob"}[key]
            if path == "/api/v1/chats/new":
                chat_id = "chat-" + owner
                chat = {"id": chat_id, "user_id": owner, "chat": payload["chat"]}
                chats[chat_id] = chat
                return chat
            if path == "/api/chat/completions":
                completions.append((key, payload["messages"]))
                return {"choices": [{"message": {"content": notebook_response()}}]}
            chat = chats[path.rsplit("/", 1)[-1]]
            self.assertEqual(chat["user_id"], owner)
            if method == "POST":
                history = payload["chat"]["history"]
                chat["chat"]["history"]["messages"].update(history["messages"])
                chat["chat"]["history"]["currentId"] = history["currentId"]
                if key == "alice-key" and lost_update[0]:
                    lost_update[0] = False
                    raise RuntimeError("response lost")
            return chat

        with patch.object(bridge, "student_account", return_value=account), \
             patch.object(bridge, "load_key", side_effect=lambda path: path), \
             patch.object(bridge, "api_request", side_effect=fake_api), \
             patch.object(bridge, "run_worker") as worker:
            with self.assertLogs("submission_bridge", level="ERROR"):
                bridge.process_pending(self.db, config)
            bridge.process_pending(self.db, config)
            self.db.execute(
                "INSERT INTO attempts (name, student, assignment, timestamp, uid, home, notebooks) "
                "VALUES ('alice-second', 'alice', 'Assignment1', '2', 42, '/home/student', ?)",
                (json.dumps({"work.ipynb": [{"cell_type": "code", "source": "alice follow-up"}]}),),
            )
            self.db.commit()
            bridge.process_pending(self.db, config)

        self.assertEqual(self.db.execute("SELECT sum(completed) FROM attempts").fetchone()[0], 3)
        self.assertEqual(len(completions), 3)
        self.assertEqual(worker.call_count, 3)
        self.assertEqual(len(chats), 2)
        self.assertIn("alice source", completions[-1][1][0]["content"])
        self.assertNotIn("bob source", json.dumps(completions[-1][1]))
        self.assertEqual(len(bridge.conversation_messages(chats["chat-ow-alice"])), 4)


if __name__ == "__main__":
    unittest.main()
