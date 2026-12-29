import asyncio
import json
import os
import tempfile
import unittest
from unittest.mock import patch

import nbformat

from openwebui.tool_jupyter_notebook import Tools


class NotebookToolTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.token = os.path.join(self.temp.name, "token")
        with open(self.token, "w", encoding="utf-8") as stream:
            stream.write("service-token")
        os.chmod(self.token, 0o600)
        self.tool = Tools()
        self.tool.valves.HUB_URL = "https://hub.example"
        self.tool.valves.TOKEN_FILE = self.token
        self.tool.valves.USER_MAP = '{"ow-alice":"alice","ow-bob":"bob"}'
        self.tool.valves.ASSIGNMENTS = '["Assignment1"]'
        self.user = {"id": "ow-alice"}
        self.metadata = {"user_message": {"content": '{"notebook":"Assignment1/work.ipynb"}'}}
        self.data = nbformat.v4.new_notebook(cells=[
            nbformat.v4.new_code_cell("print(1)", metadata={"nbgrader": {"grade_id": "a", "locked": True}},
                                      outputs=[nbformat.v4.new_output("stream", name="stdout", text="old")]),
            nbformat.v4.new_markdown_cell("hello <svg><path/></svg> world"),
        ], metadata={"kernelspec": {"name": "python3", "display_name": "Python"}})

    def test_denies_unknown_users_and_invalid_paths(self):
        with self.assertRaises(PermissionError):
            self.tool._context("Assignment1/work.ipynb", {"id": "unknown"}, self.metadata)
        for path in ("../other.ipynb", "/Assignment1/work.ipynb", "Assignment1/../secret.ipynb",
                     "Assignment2/work.ipynb", "Assignment1/work.txt"):
            with self.subTest(path=path), self.assertRaises((ValueError, PermissionError)):
                self.tool._context(path, self.user, {"user_message": {"content": json.dumps({"notebook": path})}})
        with self.assertRaises(PermissionError):
            self.tool._context("Assignment1/other.ipynb", self.user, self.metadata)

    def test_read_omits_outputs_and_svg_and_uses_mapped_server(self):
        calls = []

        def fake_request(method, url, headers, payload=None):
            calls.append((method, url))
            if "/hub/api/" in url:
                return {"servers": {"": {"ready": True}}}
            return {"type": "notebook", "writable": True, "content": self.data}

        with patch.object(self.tool, "_request", side_effect=fake_request):
            result = json.loads(asyncio.run(self.tool.read_notebook("Assignment1/work.ipynb", __user__=self.user,
                                                                    __metadata__=self.metadata)))
        self.assertIn("/user/alice/api/contents/Assignment1/work.ipynb", calls[-1][1])
        self.assertEqual(result["cells"][1]["source"], "hello [SVG omitted] world")
        self.assertNotIn("old", json.dumps(result))
        self.assertEqual(result["cells"][0]["metadata"]["nbgrader"]["grade_id"], "a")

    def test_inserts_cell_and_preserves_existing_metadata_and_outputs(self):
        saved = []
        with patch.object(self.tool, "_load", return_value=("url", {}, self.data)), \
             patch.object(self.tool, "_save", side_effect=lambda url, headers, data: saved.append(data)):
            asyncio.run(self.tool.add_cell("Assignment1/work.ipynb", 1, "markdown", "feedback", __user__=self.user))
        self.assertEqual(saved[0]["cells"][1]["source"], "feedback")
        self.assertFalse(saved[0]["cells"][1]["metadata"]["editable"])
        self.assertEqual(saved[0]["cells"][0]["outputs"][0]["text"], "old")
        self.assertEqual(saved[0]["cells"][0]["metadata"]["nbgrader"]["grade_id"], "a")

    def test_read_and_save_over_contents_api(self):
        state = {"notebook": self.data, "calls": []}

        class Response:
            status_code = 200

            def __init__(self, value):
                self.value = value

            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

            def iter_content(self, size):
                yield json.dumps(self.value).encode("utf-8")

        def fake_request(method, url, headers, json=None, **options):
            self.assertFalse(options["allow_redirects"])
            self.assertEqual(headers["Authorization"], "token service-token")
            state["calls"].append((method, url))
            if "/hub/api/" in url:
                return Response({"servers": {"": {"ready": True}}})
            if method == "PUT":
                state["notebook"] = json["content"]
                return Response({"type": "notebook"})
            return Response({"type": "notebook", "writable": True, "content": state["notebook"]})

        with patch("openwebui.tool_jupyter_notebook.requests.request", side_effect=fake_request):
            asyncio.run(self.tool.add_cell("Assignment1/work.ipynb", 2, "markdown", "feedback",
                                           __user__=self.user, __metadata__=self.metadata))
        self.assertEqual([method for method, _ in state["calls"]], ["GET", "GET", "PUT"])
        self.assertEqual(state["notebook"]["cells"][2]["source"], "feedback")
        self.assertEqual(state["notebook"]["cells"][0]["metadata"]["nbgrader"]["grade_id"], "a")

    def test_merges_nbgrader_metadata_without_erasing_other_keys(self):
        with patch.object(self.tool, "_load", return_value=("url", {}, self.data)), \
             patch.object(self.tool, "_save") as save:
            asyncio.run(self.tool.update_cell_metadata("Assignment1/work.ipynb", 0,
                                                       '{"nbgrader":{"locked":false}}', __user__=self.user))
        self.assertEqual(self.data["cells"][0]["metadata"]["nbgrader"], {"grade_id": "a", "locked": False})
        save.assert_called_once()

    def test_starts_stopped_student_server_and_waits_until_ready(self):
        replies = iter([{"servers": {}}, None, {"servers": {"": {"ready": False}}},
                        {"servers": {"": {"ready": True}}}])
        with patch.object(self.tool, "_request", side_effect=lambda *args: next(replies)) as request, \
             patch("openwebui.tool_jupyter_notebook.time.sleep"):
            self.tool._server("https://hub.example", "alice", {})
        self.assertEqual([call.args[0] for call in request.call_args_list], ["GET", "POST", "GET", "GET"])

    def test_rejects_non_private_service_token(self):
        os.chmod(self.token, 0o644)
        with self.assertRaises(PermissionError):
            self.tool._context("Assignment1/work.ipynb", self.user, self.metadata)


if __name__ == "__main__":
    unittest.main()
