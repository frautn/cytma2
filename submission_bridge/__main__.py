"""Watch an nbgrader exchange and deliver model-updated notebooks."""

import argparse
import fcntl
import hashlib
import json
import logging
import os
import pwd
import re
import sqlite3
import stat
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from urllib.parse import urlparse

import requests
from watchdog.events import FileSystemEventHandler
from watchdog.observers import Observer

from submission_bridge.file_worker import safe_parts


LOG = logging.getLogger("submission_bridge")
WORKER = Path(__file__).with_name("file_worker.py")
NAME = re.compile(r"^[A-Za-z0-9_.-]+$")
NONCE = re.compile(r"^[A-Za-z0-9_-]{12}$")
PROTOCOL_VERSION = "openwebui-tools-v1"
PREVIOUS_PROTOCOL = "notebook-json-v1"


def load_config(path):
    info = os.stat(path, follow_symlinks=False)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
        raise ValueError("Config must be a root-owned regular file, not writable by other users")
    with open(path, encoding="utf-8") as stream:
        config = json.load(stream)
    url = urlparse(config["open_webui_url"])
    if url.scheme != "https" or not url.netloc or url.username or url.password or url.query or url.fragment:
        raise ValueError("open_webui_url must be an HTTPS URL without credentials, query, or fragment")
    if not config["models"] or any(not NAME.fullmatch(k) or not v for k, v in config["models"].items()):
        raise ValueError("models must map assignment IDs to nonempty model IDs")
    if not isinstance(config.get("tool_id"), str) or not NAME.fullmatch(config["tool_id"]):
        raise ValueError("tool_id must identify the Open WebUI notebook tool")
    if config["assignment_path"].count("{assignment}") != 1:
        raise ValueError("assignment_path must contain {assignment} exactly once")
    if config.get("scan_seconds", 30) < 1:
        raise ValueError("scan_seconds must be at least one")
    if not isinstance(config["students"], dict) or not config["students"]:
        raise ValueError("students must map student IDs to Open WebUI accounts")
    user_ids = set()
    for student, details in config["students"].items():
        if not isinstance(student, str) or not NAME.fullmatch(student) or student in (".", ".."):
            raise ValueError("Invalid student ID in configuration")
        if not isinstance(details, dict) or not isinstance(details.get("user_id"), str) or not details["user_id"]:
            raise ValueError("Each student must have an Open WebUI user_id")
        if details["user_id"] in user_ids:
            raise ValueError("Each student must have a distinct Open WebUI user_id")
        user_ids.add(details["user_id"])
        if not isinstance(details.get("api_key_file"), str) or not details["api_key_file"]:
            raise ValueError("Each student must have an api_key_file")
    return config


def load_key(key_path):
    fd = os.open(key_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, encoding="utf-8") as stream:
        key_info = os.fstat(stream.fileno())
        if not stat.S_ISREG(key_info.st_mode) or key_info.st_uid != 0 or key_info.st_mode & 0o077:
            raise ValueError("API key file must be root-owned and accessible only to root")
        key = stream.read(1025)
    if len(key) > 1024:
        raise ValueError("API key file is too large")
    key = key.strip()
    if not key:
        raise ValueError("API key file is empty")
    return key


def parse_attempt(name):
    parts = name.rsplit("+", 3)
    if len(parts) == 4 and NONCE.fullmatch(parts[-1]):
        student, assignment, timestamp, _ = parts
    elif len(parts) >= 3:
        student, assignment, timestamp = name.rsplit("+", 2)
    else:
        raise ValueError("Invalid submission directory name")
    if not student or not NAME.fullmatch(assignment) or not timestamp:
        raise ValueError("Invalid student, assignment, or timestamp")
    return student, assignment, timestamp


def student_account(name):
    account = pwd.getpwnam(name)
    if account.pw_uid == 0:
        raise ValueError("The bridge cannot process submissions as root")
    return account


def run_worker(account, request):
    options = {}
    if os.geteuid() == 0:
        options = {"user": account.pw_uid, "group": account.pw_gid, "extra_groups": []}
    elif os.geteuid() != account.pw_uid:
        raise PermissionError("Bridge must run as root to access different student accounts")
    result = subprocess.run(
        [sys.executable, "-I", "-B", str(WORKER)],
        input=json.dumps(request), text=True, capture_output=True, timeout=60,
        env={"PATH": "/usr/bin:/bin", "HOME": account.pw_dir, "LANG": "C.UTF-8"},
        **options,
    )
    if result.returncode:
        raise RuntimeError(f"Student file operation failed: {result.stderr.strip()}")
    return json.loads(result.stdout) if result.stdout else None


def connect_database(path):
    parent = os.stat(os.path.dirname(os.path.abspath(path)), follow_symlinks=False)
    if not stat.S_ISDIR(parent.st_mode) or parent.st_uid != 0 or parent.st_mode & 0o077:
        raise ValueError("Database directory must be root-owned and accessible only to root")
    if os.path.lexists(path):
        info = os.stat(path, follow_symlinks=False)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o077:
            raise ValueError("Database must be a root-owned regular file accessible only to root")
    os.umask(0o077)
    db = sqlite3.connect(path)
    initialize_database(db)
    return db


def initialize_database(db):
    attempts = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'attempts'"
    ).fetchone()
    metadata = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'bridge_metadata'"
    ).fetchone()
    version = db.execute(
        "SELECT value FROM bridge_metadata WHERE key = 'protocol_version'"
    ).fetchone() if metadata else None
    if version and version[0] not in (PREVIOUS_PROTOCOL, PROTOCOL_VERSION):
        raise ValueError("Unsupported bridge database protocol version")
    if (not version or version[0] == PREVIOUS_PROTOCOL) and attempts:
        if db.execute(
            "SELECT 1 FROM attempts WHERE completed = 0 AND (responses != '{}' OR delivered != '[]') LIMIT 1"
            if version else "SELECT 1 FROM attempts WHERE completed = 0 AND responses != '{}' LIMIT 1"
        ).fetchone():
            raise ValueError("Finish pending responses with the previous bridge before upgrading")
    db.execute("""
        CREATE TABLE IF NOT EXISTS attempts (
            name TEXT PRIMARY KEY, student TEXT NOT NULL, assignment TEXT NOT NULL,
            timestamp TEXT NOT NULL, uid INTEGER NOT NULL, home TEXT NOT NULL,
            notebooks TEXT NOT NULL, responses TEXT NOT NULL DEFAULT '{}',
            delivered TEXT NOT NULL DEFAULT '[]',
            completed INTEGER NOT NULL DEFAULT 0
        )
    """)
    columns = {row[1] for row in db.execute("PRAGMA table_info(attempts)")}
    if "delivered" not in columns:
        db.execute("ALTER TABLE attempts ADD COLUMN delivered TEXT NOT NULL DEFAULT '[]'")
    if "inflight" not in columns:
        db.execute("ALTER TABLE attempts ADD COLUMN inflight TEXT")
    db.execute("""
        CREATE TABLE IF NOT EXISTS conversations (
            student TEXT NOT NULL, assignment TEXT NOT NULL, user_id TEXT NOT NULL,
            chat_id TEXT NOT NULL, key_digest TEXT NOT NULL, PRIMARY KEY (student, assignment)
        )
    """)
    db.execute("CREATE TABLE IF NOT EXISTS bridge_metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    db.execute(
        "INSERT OR REPLACE INTO bridge_metadata (key, value) VALUES ('protocol_version', ?)",
        (PROTOCOL_VERSION,),
    )
    db.commit()


def lock_database(path):
    fd = os.open(path + ".lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        raise RuntimeError("Another bridge is already using this database")
    return fd


def discover(db, inbound):
    for entry in sorted(os.scandir(inbound), key=lambda item: item.name):
        if not entry.is_dir(follow_symlinks=False):
            continue
        if db.execute("SELECT 1 FROM attempts WHERE name = ?", (entry.name,)).fetchone():
            continue
        try:
            student, assignment, timestamp = parse_attempt(entry.name)
            account = student_account(student)
            if entry.stat(follow_symlinks=False).st_uid != account.pw_uid:
                raise ValueError("Submission owner does not match student")
            marker = os.path.join(entry.path, "submission_secret.txt")
            try:
                info = os.stat(marker, follow_symlinks=False)
            except FileNotFoundError:
                continue
            if not stat.S_ISREG(info.st_mode) or info.st_size != 128:
                continue
            notebooks = run_worker(account, {
                "operation": "snapshot", "path": entry.path, "timestamp": timestamp,
            })
            db.execute(
                "INSERT INTO attempts (name, student, assignment, timestamp, uid, home, notebooks) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (entry.name, student, assignment, timestamp, account.pw_uid,
                 account.pw_dir, json.dumps(notebooks)),
            )
            db.commit()
            LOG.info("Captured submission %s", entry.name)
        except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError) as exc:
            LOG.error("Cannot capture submission %s: %s", entry.name, exc)


def api_request(config, key, method, path, payload=None):
    url = config["open_webui_url"].rstrip("/") + path
    with requests.request(
        method, url, headers={"Authorization": f"Bearer {key}"}, json=payload,
        timeout=(10, 600), allow_redirects=False, stream=True,
    ) as response:
        if not 200 <= response.status_code < 300:
            raise RuntimeError(f"Open WebUI returned HTTP {response.status_code}")
        data = bytearray()
        for chunk in response.iter_content(16_384):
            data.extend(chunk)
            if len(data) > 20_000_000:
                raise ValueError("Open WebUI response exceeds size limit")
    return json.loads(data)


def conversation(db, config, key, student, assignment):
    details = config["students"][student]
    key_digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
    row = db.execute(
        "SELECT user_id, chat_id, key_digest FROM conversations WHERE student = ? AND assignment = ?",
        (student, assignment),
    ).fetchone()
    if row:
        user_id, chat_id, previous_digest = row
        if user_id != details["user_id"]:
            raise ValueError("Configured Open WebUI user changed for existing conversation")
        if key_digest != previous_digest:
            probe = api_request(config, key, "POST", "/api/v1/chats/new", {
                "chat": {"title": "Credential verification", "history": {"messages": {}, "currentId": None}}
            })
            probe_id = probe["id"]
            if not isinstance(probe_id, str) or not re.fullmatch(r"[A-Za-z0-9-]+", probe_id):
                raise ValueError("Invalid Open WebUI chat ID")
            deleted = api_request(config, key, "DELETE", f"/api/v1/chats/{probe_id}")
            if deleted is not True:
                raise ValueError("Could not delete Open WebUI credential verification chat")
            if probe["user_id"] != user_id:
                raise ValueError("Open WebUI key does not belong to configured student account")
            db.execute(
                "UPDATE conversations SET key_digest = ? WHERE student = ? AND assignment = ?",
                (key_digest, student, assignment),
            )
            db.commit()
        chat = api_request(config, key, "GET", f"/api/v1/chats/{chat_id}")
    else:
        chat = api_request(config, key, "POST", "/api/v1/chats/new", {
            "chat": {"title": "Assignment feedback", "history": {"messages": {}, "currentId": None}}
        })
    chat_id = chat["id"]
    if not isinstance(chat_id, str) or not re.fullmatch(r"[A-Za-z0-9-]+", chat_id):
        raise ValueError("Invalid Open WebUI chat ID")
    if chat["user_id"] != details["user_id"]:
        if not row:
            deleted = api_request(config, key, "DELETE", f"/api/v1/chats/{chat_id}")
            if deleted is not True:
                raise ValueError("Could not delete incorrectly owned Open WebUI chat")
        raise ValueError("Open WebUI key does not belong to configured student account")
    if row and chat_id != row[1]:
        raise ValueError("Open WebUI returned a different chat")
    if not row:
        db.execute(
            "INSERT INTO conversations (student, assignment, user_id, chat_id, key_digest) VALUES (?, ?, ?, ?, ?)",
            (student, assignment, details["user_id"], chat_id, key_digest),
        )
        db.commit()
    return chat


def conversation_messages(chat):
    history = chat["chat"]["history"]
    messages = history["messages"]
    current = history["currentId"]
    result = []
    seen = set()
    while current is not None:
        if current in seen:
            raise ValueError("Open WebUI chat contains a message cycle")
        seen.add(current)
        message = messages[current]
        if message["role"] not in ("user", "assistant") or not isinstance(message["content"], str):
            raise ValueError("Invalid Open WebUI chat message")
        result.append({"role": message["role"], "content": message["content"]})
        current = message["parentId"]
    result.reverse()
    return result


def notebook_message(assignment_path, notebook):
    parts = safe_parts(assignment_path) + safe_parts(notebook)
    if not parts[-1].endswith(".ipynb"):
        raise ValueError("Expected a notebook path")
    return json.dumps({"notebook": "/".join(parts)}, ensure_ascii=False)


def request_notebook(config, key, assignment, content, chat):
    model = config["models"].get(assignment)
    if not model:
        raise ValueError(f"No Open WebUI model configured for assignment {assignment}")
    user_id = str(uuid.uuid4())
    assistant_id = str(uuid.uuid4())
    parent = chat["chat"]["history"]["currentId"]
    user_message = {
        "id": user_id, "parentId": parent, "childrenIds": [assistant_id],
        "role": "user", "content": content, "timestamp": int(time.time()), "models": [model],
    }
    payload = {
        "model": model,
        "messages": [*conversation_messages(chat), {"role": "user", "content": content}],
        "chat_id": chat["id"], "parent_id": parent, "user_message": user_message,
        "id": assistant_id, "tool_ids": [config["tool_id"]],
        "params": {"function_calling": "native", "tool_approval_mode": "full"},
        "stream": True,
    }
    api_request(config, key, "POST", "/api/chat/completions", payload)
    saved = api_request(config, key, "GET", f"/api/v1/chats/{chat['id']}")
    messages = saved["chat"]["history"]["messages"]
    user = messages[user_id]
    reply = messages[assistant_id]
    if (saved["id"] != chat["id"] or saved["user_id"] != chat["user_id"]
            or user.get("role") != "user" or user.get("content") != content or user.get("parentId") != parent
            or reply.get("parentId") != user_id or reply.get("role") != "assistant"
            or reply.get("done") is not True or reply.get("error")):
        raise ValueError("Open WebUI did not complete the expected chat turn")
    response = reply.get("content")
    if not isinstance(response, str) or response.strip() != "[BRIDGE_SUCCESS]":
        raise ValueError("Model did not return [BRIDGE_SUCCESS]; manual review required")
    return response


def resolve_inflight(db, name, resolution):
    row = db.execute(
        "SELECT inflight, delivered, responses FROM attempts WHERE name = ? AND completed = 0", (name,)
    ).fetchone()
    if not row or not row[0]:
        raise ValueError("Attempt has no uncertain notebook operation")
    notebook, delivered_json, responses_json = row
    delivered = json.loads(delivered_json)
    responses = json.loads(responses_json)
    if resolution == "done":
        if notebook not in delivered:
            delivered.append(notebook)
        responses[notebook] = "[MANUALLY_RESOLVED]"
    elif resolution != "retry":
        raise ValueError("Resolution must be done or retry")
    db.execute("UPDATE attempts SET delivered = ?, responses = ?, inflight = NULL WHERE name = ?",
               (json.dumps(delivered), json.dumps(responses), name))
    db.commit()
    LOG.warning("Manually resolved submission %s notebook %s as %s", name, notebook, resolution)


def process_pending(db, config):
    blocked = set()
    rows = db.execute(
        "SELECT name, student, assignment, uid, home, notebooks, responses, delivered, inflight FROM attempts "
        "WHERE completed = 0 ORDER BY timestamp, name"
    ).fetchall()
    for name, student, assignment, uid, home, notebooks_json, responses_json, delivered_json, inflight in rows:
        group = (student, assignment)
        if group in blocked:
            continue
        if inflight:
            blocked.add(group)
            LOG.error("Submission %s has an uncertain tool execution for %s; manual review required", name, inflight)
            continue
        try:
            account = student_account(student)
            if account.pw_uid != uid or account.pw_dir != home:
                raise ValueError("Student account changed since capture")
            notebooks = json.loads(notebooks_json)
            responses = json.loads(responses_json)
            delivered = json.loads(delivered_json)
            assignment_path = config["assignment_path"].replace("{assignment}", assignment)
            for notebook in notebooks:
                if notebook in delivered:
                    continue
                details = config["students"][student]
                key = load_key(details["api_key_file"])
                chat = conversation(db, config, key, student, assignment)
                if notebook not in responses:
                    content = notebook_message(assignment_path, notebook)
                    if not config["models"].get(assignment):
                        raise ValueError(f"No Open WebUI model configured for assignment {assignment}")
                    conversation_messages(chat)
                    db.execute("UPDATE attempts SET inflight = ? WHERE name = ?", (notebook, name))
                    db.commit()
                    responses[notebook] = request_notebook(config, key, assignment, content, chat)
                delivered.append(notebook)
                db.execute("UPDATE attempts SET responses = ?, delivered = ?, inflight = NULL WHERE name = ?",
                           (json.dumps(responses), json.dumps(delivered), name))
                db.commit()
            db.execute("UPDATE attempts SET completed = 1 WHERE name = ?", (name,))
            db.commit()
            LOG.info("Delivered submission %s", name)
        except (OSError, ValueError, KeyError, IndexError, TypeError, RuntimeError,
                requests.RequestException, subprocess.SubprocessError) as exc:
            blocked.add(group)
            pending = db.execute("SELECT inflight FROM attempts WHERE name = ?", (name,)).fetchone()
            if pending and pending[0]:
                LOG.error("Submission %s failed; manual review required: %s", name, exc)
            else:
                LOG.error("Submission %s failed; will retry: %s", name, exc)


class WakeOnEvent(FileSystemEventHandler):
    def __init__(self, wake):
        self.wake = wake

    def on_created(self, event):
        self.wake.set()

    def on_modified(self, event):
        self.wake.set()

    def on_closed(self, event):
        self.wake.set()

    def on_moved(self, event):
        self.wake.set()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, help="Root-owned JSON configuration")
    parser.add_argument("--resolve-attempt", help="Resolve a manually reviewed, uncertain attempt")
    parser.add_argument("--resolution", choices=("done", "retry"), help="Resolution for the uncertain notebook")
    args = parser.parse_args()
    if bool(args.resolve_attempt) != bool(args.resolution):
        parser.error("--resolve-attempt and --resolution must be supplied together")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if os.geteuid() != 0:
        parser.error("The bridge must run as root so file operations can run as each student")
    config = load_config(args.config)
    inbound = Path(config["exchange_root"]) / config["course_id"] / "inbound"
    if not NAME.fullmatch(config["course_id"]) or not inbound.is_dir():
        raise ValueError("Invalid course ID or missing inbound directory")
    db = connect_database(config["database"])
    lock_fd = lock_database(config["database"])
    if args.resolve_attempt:
        try:
            resolve_inflight(db, args.resolve_attempt, args.resolution)
        finally:
            db.close()
            os.close(lock_fd)
        return
    wake = threading.Event()
    observer = Observer()
    observer.schedule(WakeOnEvent(wake), str(inbound), recursive=True)
    observer.start()
    try:
        while True:
            wake.clear()
            discover(db, str(inbound))
            process_pending(db, config)
            wake.wait(config.get("scan_seconds", 30))
    finally:
        observer.stop()
        observer.join()
        db.close()
        os.close(lock_fd)


if __name__ == "__main__":
    main()
