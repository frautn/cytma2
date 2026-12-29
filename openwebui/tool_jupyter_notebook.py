"""
title: Student Notebook Feedback
requirements: requests, nbformat
version: 1.0
"""

import asyncio
import json
import os
import re
import stat
import time
from urllib.parse import quote, urlsplit

import nbformat
import requests
from pydantic import BaseModel, Field


MAX_NOTEBOOK_BYTES = 10_000_000
MAX_SOURCE_BYTES = 200_000
NAME = re.compile(r"^[A-Za-z0-9_.-]+$")
SVG = re.compile(r"<svg\b[^>]*>.*?</svg\s*>", re.IGNORECASE | re.DOTALL)
DATA_IMAGE = re.compile(r"data:image/[a-zA-Z0-9.+-]+;base64,[a-zA-Z0-9+/=\s]+", re.IGNORECASE)


def merge_metadata(target, updates):
    for key, value in updates.items():
        if isinstance(value, dict) and isinstance(target.get(key), dict):
            merge_metadata(target[key], value)
        else:
            target[key] = value


class Tools:
    class Valves(BaseModel):
        HUB_URL: str = Field(default="", description="HTTPS origin of the JupyterHub server")
        TOKEN_FILE: str = Field(default="", description="Path to the protected JupyterHub service token file")
        USER_MAP: str = Field(default="{}", description="JSON object mapping OpenWebUI user IDs to Hub usernames")
        ASSIGNMENTS: str = Field(default="[]", description="JSON array of allowed assignment directory names")
        START_TIMEOUT: int = Field(default=120, description="Maximum seconds to wait for a student server")

    def __init__(self):
        self.valves = self.Valves()

    def _context(self, notebook, user, metadata):
        url = urlsplit(self.valves.HUB_URL)
        if (url.scheme != "https" or not url.netloc or url.username or url.password
                or url.path not in ("", "/") or url.query or url.fragment):
            raise ValueError("HUB_URL must be an HTTPS origin")
        users = json.loads(self.valves.USER_MAP)
        assignments = json.loads(self.valves.ASSIGNMENTS)
        user_id = user.get("id") if isinstance(user, dict) else None
        if not isinstance(users, dict) or not isinstance(user_id, str) or user_id not in users:
            raise PermissionError("OpenWebUI user is not mapped to a JupyterHub account")
        if not all(isinstance(value, str) for value in users.values()) or len(set(users.values())) != len(users):
            raise ValueError("JupyterHub username mappings must be unique")
        username = users[user_id]
        if not isinstance(username, str) or not NAME.fullmatch(username) or username in (".", ".."):
            raise ValueError("Invalid JupyterHub username mapping")
        if not isinstance(notebook, str) or "\\" in notebook:
            raise ValueError("Invalid notebook path")
        message = metadata.get("user_message") if isinstance(metadata, dict) else None
        try:
            requested = json.loads(message["content"])
        except (TypeError, KeyError, ValueError):
            raise PermissionError("The current user message must identify one notebook") from None
        if not isinstance(requested, dict) or set(requested) != {"notebook"} or requested["notebook"] != notebook:
            raise PermissionError("Notebook does not match the current user message")
        parts = notebook.split("/")
        if (len(parts) < 2 or any(not part or part in (".", "..") for part in parts)
                or any(any(ord(c) < 32 for c in part) for part in parts)
                or not parts[-1].endswith(".ipynb")):
            raise ValueError("Notebook must be an assignment-relative .ipynb path")
        if (not isinstance(assignments, list) or not all(isinstance(a, str) and NAME.fullmatch(a)
                                                         and a not in (".", "..") for a in assignments)
                or parts[0] not in assignments):
            raise PermissionError("Assignment is not allowed")
        fd = os.open(self.valves.TOKEN_FILE, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, encoding="utf-8") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
                raise PermissionError("Service token must be a private file owned by the OpenWebUI process user")
            token = stream.read(1025).strip()
        if not token or len(token) > 1024:
            raise ValueError("Invalid JupyterHub service token file")
        return self.valves.HUB_URL.rstrip("/"), username, parts, {"Authorization": f"token {token}"}

    def _request(self, method, url, headers, payload=None):
        with requests.request(method, url, headers=headers, json=payload, timeout=(10, 30),
                              allow_redirects=False, stream=True) as response:
            if not 200 <= response.status_code < 300:
                raise RuntimeError(f"JupyterHub returned HTTP {response.status_code}")
            data = bytearray()
            for chunk in response.iter_content(16384):
                data.extend(chunk)
                if len(data) > MAX_NOTEBOOK_BYTES:
                    raise ValueError("JupyterHub response exceeds the size limit")
            return json.loads(data) if data else None

    def _server(self, base, username, headers):
        if not 1 <= self.valves.START_TIMEOUT <= 600:
            raise ValueError("START_TIMEOUT must be between 1 and 600 seconds")
        endpoint = base + "/hub/api/users/" + quote(username, safe="")
        user = self._request("GET", endpoint, headers)
        server = user.get("servers", {}).get("")
        if server and server.get("ready"):
            return
        if not server or not server.get("pending"):
            self._request("POST", endpoint + "/server", headers)
        deadline = time.monotonic() + self.valves.START_TIMEOUT
        while time.monotonic() < deadline:
            user = self._request("GET", endpoint, headers)
            server = user.get("servers", {}).get("")
            if server and server.get("ready"):
                return
            time.sleep(2)
        raise TimeoutError("Student Jupyter server did not start")

    def _load(self, notebook, user, metadata):
        base, username, parts, headers = self._context(notebook, user, metadata)
        self._server(base, username, headers)
        path = "/".join(quote(part, safe="") for part in parts)
        url = base + "/user/" + quote(username, safe="") + "/api/contents/" + path
        result = self._request("GET", url, headers)
        if not isinstance(result, dict) or result.get("type") != "notebook" or not result.get("writable"):
            raise ValueError("Notebook is unavailable or not writable")
        content = result.get("content")
        if not isinstance(content, dict) or content.get("nbformat") != 4:
            raise ValueError("Expected an nbformat 4 notebook")
        nbformat.validate(content)
        return url, headers, content

    def _save(self, url, headers, notebook):
        nbformat.validate(notebook)
        payload = {"type": "notebook", "format": "json", "content": notebook}
        if len(json.dumps(payload, ensure_ascii=False).encode("utf-8")) > MAX_NOTEBOOK_BYTES:
            raise ValueError("Updated notebook exceeds the size limit")
        result = self._request("PUT", url, headers, payload)
        if not isinstance(result, dict) or result.get("type") != "notebook":
            raise ValueError("Jupyter Server did not confirm the notebook save")

    async def read_notebook(self, notebook: str, __user__: dict = None, __metadata__: dict = None) -> str:
        """
        Read code and Markdown cells from a student's working notebook.
        :param notebook: Assignment-relative notebook path from the submission message.
        :return: JSON containing indexed cell sources and relevant metadata.
        """
        return await asyncio.to_thread(self._read_notebook, notebook, __user__, __metadata__)

    def _read_notebook(self, notebook, user, metadata):
        _, _, data = self._load(notebook, user, metadata)
        cells = []
        for index, cell in enumerate(data["cells"]):
            if cell["cell_type"] not in ("code", "markdown"):
                continue
            source = cell["source"]
            if isinstance(source, list):
                source = "".join(source)
            source = SVG.sub("[SVG omitted]", source)
            source = DATA_IMAGE.sub("[image omitted]", source)
            if len(source.encode("utf-8")) > MAX_SOURCE_BYTES:
                raise ValueError(f"Cell {index} source exceeds the model input limit")
            metadata = cell.get("metadata", {})
            cells.append({"index": index, "cell_type": cell["cell_type"], "source": source,
                          "metadata": {k: metadata[k] for k in ("nbgrader", "editable", "deletable")
                                       if k in metadata}})
        return json.dumps({"cells": cells}, ensure_ascii=False)

    async def add_cell(self, notebook: str, index: int, cell_type: str, source: str, readonly: bool = True,
                       __user__: dict = None, __metadata__: dict = None) -> str:
        """
        Insert a code or Markdown cell while preserving the existing notebook.
        :param notebook: Assignment-relative notebook path from the submission message.
        :param index: Zero-based position; use the number of cells to append.
        :param cell_type: Either "markdown" or "code".
        :param source: Complete source for the new cell.
        :param readonly: Make the cell non-editable and non-deletable in Jupyter.
        :return: Confirmation of the saved cell.
        """
        return await asyncio.to_thread(self._add_cell, notebook, index, cell_type, source, readonly,
                                       __user__, __metadata__)

    def _add_cell(self, notebook, index, cell_type, source, readonly, user, metadata):
        if cell_type not in ("markdown", "code"):
            raise ValueError("Cell type must be markdown or code")
        if not isinstance(source, str) or not source or len(source.encode("utf-8")) > MAX_SOURCE_BYTES:
            raise ValueError("Invalid or oversized cell source")
        url, headers, data = self._load(notebook, user, metadata)
        if type(index) is not int or not 0 <= index <= len(data["cells"]):
            raise ValueError("Cell index is out of range")
        cell = (nbformat.v4.new_markdown_cell(source) if cell_type == "markdown"
                else nbformat.v4.new_code_cell(source))
        if readonly:
            cell["metadata"].update({"editable": False, "deletable": False})
        data["cells"].insert(index, cell)
        self._save(url, headers, data)
        return f"Saved {cell_type} cell at index {index}."

    async def update_cell_metadata(self, notebook: str, index: int, metadata_json: str,
                                   __user__: dict = None, __metadata__: dict = None) -> str:
        """
        Merge metadata into an existing cell without changing its source or outputs.
        :param notebook: Assignment-relative notebook path from the submission message.
        :param index: Zero-based cell index.
        :param metadata_json: JSON object containing metadata keys to set.
        :return: Confirmation of the saved metadata.
        """
        return await asyncio.to_thread(self._update_cell_metadata, notebook, index, metadata_json,
                                       __user__, __metadata__)

    def _update_cell_metadata(self, notebook, index, metadata_json, user, request_metadata):
        metadata = json.loads(metadata_json)
        if not isinstance(metadata, dict) or len(metadata_json.encode("utf-8")) > MAX_SOURCE_BYTES:
            raise ValueError("Metadata must be a reasonably sized JSON object")
        url, headers, data = self._load(notebook, user, request_metadata)
        if type(index) is not int or not 0 <= index < len(data["cells"]):
            raise ValueError("Cell index is out of range")
        merge_metadata(data["cells"][index]["metadata"], metadata)
        self._save(url, headers, data)
        return f"Saved metadata for cell {index}."

    async def update_notebook_metadata(self, notebook: str, metadata_json: str, __user__: dict = None,
                                       __metadata__: dict = None) -> str:
        """
        Merge metadata into a notebook without changing its cells.
        :param notebook: Assignment-relative notebook path from the submission message.
        :param metadata_json: JSON object containing notebook metadata keys to set.
        :return: Confirmation of the saved metadata.
        """
        return await asyncio.to_thread(self._update_notebook_metadata, notebook, metadata_json,
                                       __user__, __metadata__)

    def _update_notebook_metadata(self, notebook, metadata_json, user, request_metadata):
        metadata = json.loads(metadata_json)
        if not isinstance(metadata, dict) or len(metadata_json.encode("utf-8")) > MAX_SOURCE_BYTES:
            raise ValueError("Metadata must be a reasonably sized JSON object")
        url, headers, data = self._load(notebook, user, request_metadata)
        merge_metadata(data["metadata"], metadata)
        self._save(url, headers, data)
        return "Saved notebook metadata."
