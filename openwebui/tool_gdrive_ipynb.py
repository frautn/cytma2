"""
title: Google Drive Notebook Manager
author: EP (gemini)
requirements: google-api-python-client, google-auth
version: 2.0
"""

import io
import json
import re
from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseDownload, MediaIoBaseUpload
from pydantic import BaseModel, Field


class Tools:
    class Valves(BaseModel):
        CREDENTIALS_PATH: str = Field(
            default="/app/gdrive-creds.json",
            description="Path to the Google Service Account JSON key inside the container.",
        )

    def __init__(self):
        self.valves = self.Valves()

    def _get_service(self):
        creds = service_account.Credentials.from_service_account_file(
            self.valves.CREDENTIALS_PATH,
            scopes=["https://www.googleapis.com/auth/drive"],
        )
        return build("drive", "v3", credentials=creds)

    def _extract_file_id(self, file_link_or_id: str) -> str:
        """Extracts the Google Drive file ID from a URL or returns it if already an ID."""
        match = re.search(r"/d/([a-zA-Z0-9_-]+)", file_link_or_id)
        return match.group(1) if match else file_link_or_id.strip()

    def _download_notebook(self, service, file_id: str) -> dict:
        request = service.files().get_media(fileId=file_id)
        fh = io.BytesIO()
        downloader = MediaIoBaseDownload(fh, request)
        done = False
        while not done:
            _, done = downloader.next_chunk()
        return json.loads(fh.getvalue().decode("utf-8"))

    def _upload_notebook(self, service, file_id: str, nb: dict) -> dict:
        raw_bytes = json.dumps(nb, indent=2, ensure_ascii=False).encode("utf-8")
        fh = io.BytesIO(raw_bytes)
        media = MediaIoBaseUpload(
            fh, mimetype="application/x-ipynb+json", resumable=False
        )
        return (
            service.files()
            .update(fileId=file_id, media_body=media, fields="id, name, modifiedTime")
            .execute()
        )

    async def read_gdrive_notebook(self, file_link_or_id: str) -> str:
        """
        Reads a Jupyter notebook (.ipynb) from Google Drive and returns a clean,
        indexed view of each cell's type and source code (omitting heavy outputs).
        :param file_link_or_id: The Google Drive shared link or File ID.
        :return: Indexed list of cells in the notebook.
        """
        try:
            service = self._get_service()
            file_id = self._extract_file_id(file_link_or_id)
            nb = self._download_notebook(service, file_id)

            cells = nb.get("cells", [])
            if not cells:
                return "The notebook has no cells."

            lines = [f"Notebook contains {len(cells)} cell(s):\n"]
            for idx, cell in enumerate(cells):
                cell_type = cell.get("cell_type", "unknown")
                source = cell.get("source", "")
                if isinstance(source, list):
                    source = "".join(source)
                lines.append(f"--- CELL [{idx}] ({cell_type}) ---\n{source}\n")

            return "\n".join(lines)
        except Exception as e:
            return f"Error reading notebook: {str(e)}"

    async def update_notebook_cell(
        self, file_link_or_id: str, cell_index: int, new_source: str
    ) -> str:
        """
        Replaces the source content of a single cell in a Google Drive .ipynb file
        in-place, preserving all other cells, outputs, and metadata.
        :param file_link_or_id: The Google Drive shared link or File ID.
        :param cell_index: Zero-based index of the cell to modify.
        :param new_source: The complete new code or markdown text for that cell.
        :return: Confirmation message.
        """
        try:
            service = self._get_service()
            file_id = self._extract_file_id(file_link_or_id)
            nb = self._download_notebook(service, file_id)

            cells = nb.get("cells", [])
            if cell_index < 0 or cell_index >= len(cells):
                return f"Invalid cell_index {cell_index}. Notebook has {len(cells)} cells (0 to {len(cells) - 1})."

            # Store as list of lines preserving trailing newlines (standard ipynb format)
            cells[cell_index]["source"] = new_source.splitlines(keepends=True)

            # Clear stale outputs on code cells since the code changed
            if cells[cell_index].get("cell_type") == "code":
                cells[cell_index]["outputs"] = []
                cells[cell_index]["execution_count"] = None

            updated = self._upload_notebook(service, file_id, nb)
            return (
                f"Successfully updated CELL [{cell_index}] in '{updated.get('name')}' "
                f"at {updated.get('modifiedTime')}."
            )
        except Exception as e:
            return f"Error updating cell: {str(e)}"

    async def insert_notebook_cell(
        self,
        file_link_or_id: str,
        cell_index: int,
        cell_type: str,
        source: str,
    ) -> str:
        """
        Inserts a new code or markdown cell into a Google Drive .ipynb file at cell_index.
        Use cell_index equal to the total number of cells to append at the end.
        :param file_link_or_id: The Google Drive shared link or File ID.
        :param cell_index: Zero-based position where the new cell should be inserted.
        :param cell_type: Either 'code' or 'markdown'.
        :param source: The content of the new cell.
        :return: Confirmation message.
        """
        try:
            if cell_type not in ("code", "markdown"):
                return "Invalid cell_type. Must be 'code' or 'markdown'."

            service = self._get_service()
            file_id = self._extract_file_id(file_link_or_id)
            nb = self._download_notebook(service, file_id)

            new_cell = {
                "cell_type": cell_type,
                "metadata": {},
                "source": source.splitlines(keepends=True),
            }
            if cell_type == "code":
                new_cell["outputs"] = []
                new_cell["execution_count"] = None

            cells = nb.setdefault("cells", [])
            insert_at = max(0, min(cell_index, len(cells)))
            cells.insert(insert_at, new_cell)

            updated = self._upload_notebook(service, file_id, nb)
            return (
                f"Successfully inserted new {cell_type} cell at index {insert_at} "
                f"in '{updated.get('name')}' at {updated.get('modifiedTime')}."
            )
        except Exception as e:
            return f"Error inserting cell: {str(e)}"
