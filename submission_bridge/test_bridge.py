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

    def test_waits_for_completion_and_captures_notebook_paths(self):
        first, _ = self.submission()
        second, path = self.submission("2026-01-01 12:00:01.000000 UTC", complete=False)
        bridge.discover(self.db, str(self.inbound))
        rows = self.db.execute("SELECT name, notebooks FROM attempts").fetchall()
        self.assertEqual([row[0] for row in rows], [first])
        self.assertEqual(json.loads(rows[0][1]), {"work.ipynb": None})
        (path / "submission_secret.txt").write_text("a" * 128, encoding="utf-8")
        bridge.discover(self.db, str(self.inbound))
        bridge.discover(self.db, str(self.inbound))
        self.assertEqual(self.db.execute("SELECT count(*) FROM attempts").fetchone()[0], 2)
        self.assertTrue(self.db.execute("SELECT 1 FROM attempts WHERE name = ?", (second,)).fetchone())

    def test_successful_tool_call_is_recorded_without_local_delivery(self):
        name, _ = self.submission()
        bridge.discover(self.db, str(self.inbound))
        config = {
            "assignment_path": "course/{assignment}",
            "students": {self.account.pw_name: {"api_key_file": "key"}},
            "models": {"Assignment1": "model"},
        }
        with patch.object(bridge, "load_key", return_value="key"), \
             patch.object(bridge, "conversation", return_value={"chat": {"history": {
                 "messages": {}, "currentId": None}}}), \
             patch.object(bridge, "request_notebook", return_value="[BRIDGE_SUCCESS]") as request, \
             patch.object(bridge, "run_worker") as worker:
            bridge.process_pending(self.db, config)
            self.db.execute("UPDATE attempts SET completed = 0 WHERE name = ?", (name,))
            self.db.commit()
            bridge.process_pending(self.db, config)
        self.assertEqual(json.loads(request.call_args.args[3]), {"notebook": "course/Assignment1/work.ipynb"})
        self.assertEqual(request.call_count, 1)
        worker.assert_not_called()

    def test_failed_older_attempt_blocks_newer_attempt(self):
        self.submission()
        self.submission("2026-01-01 12:00:01.000000 UTC")
        bridge.discover(self.db, str(self.inbound))
        config = {
            "assignment_path": "{assignment}",
            "students": {self.account.pw_name: {"api_key_file": "key"}},
            "models": {"Assignment1": "model"},
        }
        with patch.object(bridge, "load_key", return_value="key"), \
             patch.object(bridge, "conversation", return_value={"chat": {"history": {
                 "messages": {}, "currentId": None}}}), \
             patch.object(bridge, "request_notebook", side_effect=RuntimeError("unavailable")) as request:
            with self.assertLogs("submission_bridge", level="ERROR"):
                bridge.process_pending(self.db, config)
        self.assertEqual(request.call_count, 1)
        self.assertEqual(self.db.execute("SELECT sum(completed) FROM attempts").fetchone()[0], 0)

    def test_uncertain_tool_call_is_not_retried(self):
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
             patch.object(bridge, "conversation", return_value={"chat": {"history": {
                 "messages": {}, "currentId": None}}}), \
             patch.object(bridge, "request_notebook", side_effect=[
                 "[BRIDGE_SUCCESS]", RuntimeError("unavailable")
             ]) as request:
            with self.assertLogs("submission_bridge", level="ERROR"):
                bridge.process_pending(self.db, config)
                bridge.process_pending(self.db, config)
        self.assertEqual([json.loads(call.args[3])["notebook"] for call in request.call_args_list],
                         ["Assignment1/first.ipynb", "Assignment1/second.ipynb"])
        self.assertEqual(self.db.execute("SELECT inflight FROM attempts").fetchone()[0], "second.ipynb")

    def test_operator_can_resolve_uncertain_tool_call(self):
        name, _ = self.submission()
        bridge.discover(self.db, str(self.inbound))
        self.db.execute("UPDATE attempts SET inflight = 'work.ipynb' WHERE name = ?", (name,))
        self.db.commit()
        with self.assertLogs("submission_bridge", level="WARNING"):
            bridge.resolve_inflight(self.db, name, "done")
        delivered, inflight = self.db.execute("SELECT delivered, inflight FROM attempts").fetchone()
        self.assertEqual(json.loads(delivered), ["work.ipynb"])
        self.assertIsNone(inflight)
        with self.assertRaisesRegex(ValueError, "no uncertain"):
            bridge.resolve_inflight(self.db, name, "retry")

    def test_operator_can_authorize_retry_after_review(self):
        name, _ = self.submission()
        bridge.discover(self.db, str(self.inbound))
        self.db.execute("UPDATE attempts SET inflight = 'work.ipynb' WHERE name = ?", (name,))
        self.db.commit()
        with self.assertLogs("submission_bridge", level="WARNING"):
            bridge.resolve_inflight(self.db, name, "retry")
        self.assertEqual(self.db.execute("SELECT delivered, inflight FROM attempts").fetchone(), ("[]", None))

    def test_rejects_submission_symlinks(self):
        _, path = self.submission()
        (path / "link").symlink_to(self.root, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "Symlink"):
            file_worker.snapshot(str(path), self.timestamp)

    def test_rejects_traversal_in_destination(self):
        with self.assertRaises(ValueError):
            bridge.notebook_message("../other", "work.ipynb")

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

    def test_request_sends_only_notebook_reference_and_continues_saved_chat(self):
        config = {"models": {"Assignment1": "course-model"}, "tool_id": "notebook_tool"}
        chat = {"id": "chat-a", "user_id": "alice", "chat": {"history": {
            "messages": {"previous": {"role": "assistant", "content": "old", "parentId": None}},
            "currentId": "previous",
        }}}
        content = bridge.notebook_message("Assignment1", "sub/work.ipynb")
        sent = {}

        def fake_api(config, key, method, path, payload=None):
            if method == "POST":
                sent.update(payload)
                return None
            user = sent["user_message"]
            return {"id": "chat-a", "user_id": "alice", "chat": {"history": {
                "messages": {user["id"]: user, sent["id"]: {
                    "role": "assistant", "content": "[BRIDGE_SUCCESS]", "done": True,
                    "parentId": user["id"],
                }}
            }}}

        with patch.object(bridge, "api_request", side_effect=fake_api):
            result = bridge.request_notebook(config, "key", "Assignment1", content, chat)
        self.assertEqual(result, "[BRIDGE_SUCCESS]")
        self.assertEqual(sent["messages"], [{"role": "assistant", "content": "old"},
                                             {"role": "user", "content": content}])
        self.assertEqual(json.loads(content), {"notebook": "Assignment1/sub/work.ipynb"})
        self.assertEqual(sent["tool_ids"], ["notebook_tool"])
        self.assertEqual(sent["chat_id"], "chat-a")
        self.assertTrue(sent["stream"])
        self.assertEqual(sent["parent_id"], "previous")

    def test_missing_success_tag_does_not_complete_attempt(self):
        name, _ = self.submission()
        bridge.discover(self.db, str(self.inbound))
        config = {"assignment_path": "{assignment}", "students": {self.account.pw_name: {"api_key_file": "key"}},
                  "models": {"Assignment1": "model"}, "tool_id": "notebook_tool"}
        chat = {"id": "chat-a", "user_id": "alice", "chat": {"history": {"messages": {}, "currentId": None}}}
        def fake_api(config, key, method, path, payload=None):
            if method == "POST":
                user = payload["user_message"]
                chat["chat"]["history"]["messages"] = {user["id"]: user, payload["id"]: {
                    "role": "assistant", "content": "[BRIDGE_ERROR]", "done": True, "parentId": user["id"]
                }}
                return None
            return chat
        with patch.object(bridge, "load_key", return_value="key"), \
             patch.object(bridge, "conversation", return_value=chat), \
             patch.object(bridge, "api_request", side_effect=fake_api):
            with self.assertLogs("submission_bridge", level="ERROR"):
                bridge.process_pending(self.db, config)
        self.assertEqual(self.db.execute("SELECT completed, inflight FROM attempts WHERE name = ?", (name,)).fetchone(),
                         (0, "work.ipynb"))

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

    def test_upgrade_refuses_pending_notebook_json_responses(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.execute("CREATE TABLE attempts (completed INTEGER, responses TEXT, delivered TEXT)")
        db.execute("INSERT INTO attempts VALUES (0, ?, ?)", ('{"work.ipynb":"old response"}', "[]"))
        db.execute("CREATE TABLE bridge_metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        db.execute("INSERT INTO bridge_metadata VALUES ('protocol_version', 'notebook-json-v1')")
        with self.assertRaisesRegex(ValueError, "previous bridge"):
            bridge.initialize_database(db)

    def test_multi_student_chat_and_follow_up(self):
        config = {
            "assignment_path": "{assignment}",
            "models": {"Assignment1": "model"},
            "tool_id": "notebook_tool",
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
        def fake_api(config, key, method, path, payload=None):
            owner = {"alice-key": "ow-alice", "bob-key": "ow-bob"}[key]
            if path == "/api/v1/chats/new":
                chat_id = "chat-" + owner
                chat = {"id": chat_id, "user_id": owner, "chat": payload["chat"]}
                chats[chat_id] = chat
                return chat
            if path == "/api/chat/completions":
                completions.append((key, payload["messages"]))
                chat = chats[payload["chat_id"]]
                user = payload["user_message"]
                assistant = {"id": payload["id"], "parentId": user["id"], "role": "assistant",
                             "content": "[BRIDGE_SUCCESS]", "done": True}
                chat["chat"]["history"]["messages"].update({user["id"]: user, assistant["id"]: assistant})
                chat["chat"]["history"]["currentId"] = assistant["id"]
                return None
            chat = chats[path.rsplit("/", 1)[-1]]
            self.assertEqual(chat["user_id"], owner)
            return chat

        with patch.object(bridge, "student_account", return_value=account), \
             patch.object(bridge, "load_key", side_effect=lambda path: path), \
             patch.object(bridge, "api_request", side_effect=fake_api):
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
        self.assertEqual(len(chats), 2)
        self.assertEqual(json.loads(completions[-1][1][-1]["content"]), {"notebook": "Assignment1/work.ipynb"})
        self.assertNotIn("bob source", json.dumps(completions[-1][1]))
        self.assertEqual(len(bridge.conversation_messages(chats["chat-ow-alice"])), 4)


if __name__ == "__main__":
    unittest.main()
