## Sharing a file with a model

To let Opwn WebUI (the model in it) access a file on the web, we can use GDrive.

I'm using a service account. Add the service account email to the people allowed to access the file (in the share menu).

---

### Step 1: Set up Google Drive API Access (Service Account)

Since your server is headless (no browser for OAuth popups), a Service Account is ideal.

1. Go to the [Google Cloud Console](https://console.cloud.google.com/) and create a project.
2. Enable the **Google Drive API**.
3. Go to **IAM & Admin → Service Accounts** and create a new service account.
4. Click on the service account → **Keys** → **Add Key → Create new key (JSON)**. Download this file.
5. Note the service account's email address (e.g., `openwebui-bot@your-project.iam.gserviceaccount.com`).
6. **Share your `.txt` file in Google Drive** directly with that service account email and grant it **Editor** permissions.
7. Copy the **File ID** from the Google Drive link. (In `[https://drive.google.com/file/d/1aBcDeFgHiJkLmNoPqRsTuVwXyZ/view](https://drive.google.com/file/d/1aBcDeFgHiJkLmNoPqRsTuVwXyZ/view)`, the ID is `1aBcDeFgHiJkLmNoPqRsTuVwXyZ`).

### Step 2: Mount the Credentials & Install Dependencies on OCI

Upload the downloaded JSON key file to your OCI Ubuntu machine (e.g., `/opt/open-webui/gdrive-creds.json`).


```bash
# Create the directory
sudo mkdir -p /opt/open-webui

# Move/copy your JSON key there (adjust the source path as needed)
sudo cp ~/gdrive-creds.json /opt/open-webui/gdrive-creds.json

# Set ownership to ubuntu (or root) and restrict permissions
sudo chown ubuntu:ubuntu /opt/open-webui
sudo chmod 755 /opt/open-webui

sudo chown ubuntu:ubuntu /opt/open-webui/gdrive-creds.json
sudo chmod 600 /opt/open-webui/gdrive-creds.json

```

* **Folder (`/opt/open-webui`):** `755` (`drwxr-xr-x`). Allows `ubuntu` to manage it and allows other processes/Docker to traverse into it.
* **File (`gdrive-creds.json`):** `600` (`-rw-------`). Only the owner can read or write it—no other local users on the server can view your Google Service Account private key.

If you are running Open WebUI via **Docker** (standard), mount the key file into the container and install the Google API Python client:

* Add this volume to your `docker-compose.yml` or `docker run` command:
```yaml
volumes:
  - /opt/open-webui/gdrive-creds.json:/app/gdrive-creds.json:ro

```

Restart and confirm the JSON file is mounted and readable inside the container:
```bash
docker exec <name-of-container> ls -l /app/gdrive-creds.json

```


* Inside Open WebUI, Tools can automatically install PyPI dependencies if you declare them in the docstring/header (shown below).

### Step 3: Create the Tool in Open WebUI

In Open WebUI, go to **Workspace → Tools → + Create New Tool**. Name it **GDrive File Manager** and paste the following Python code for modifying a TXT file:

```python
"""
title: Google Drive TXT Manager
author: your-name
requirements: google-api-python-client, google-auth
version: 1.0
"""

import io
import os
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

    def read_gdrive_txt(self, file_link_or_id: str) -> str:
        """
        Reads the content of a .txt file from Google Drive.
        :param file_link_or_id: The Google Drive shared link or File ID.
        :return: The text content of the file.
        """
        try:
            service = self._get_service()
            file_id = self._extract_file_id(file_link_or_id)
            request = service.files().get_media(fileId=file_id)

            fh = io.BytesIO()
            downloader = MediaIoBaseDownload(fh, request)
            done = False
            while not done:
                status, done = downloader.next_chunk()

            return fh.getvalue().decode("utf-8")
        except Exception as e:
            return f"Error reading file: {str(e)}"

    def update_gdrive_txt(self, file_link_or_id: str, new_content: str) -> str:
        """
        Overwrites a .txt file on Google Drive in-place with updated content.
        :param file_link_or_id: The Google Drive shared link or File ID.
        :param new_content: The complete updated text to write to the file.
        :return: Confirmation message.
        """
        try:
            service = self._get_service()
            file_id = self._extract_file_id(file_link_or_id)

            fh = io.BytesIO(new_content.encode("utf-8"))
            media = MediaIoBaseUpload(fh, mimetype="text/plain", resumable=False)

            updated_file = (
                service.files()
                .update(fileId=file_id, media_body=media, fields="id, name, modifiedTime")
                .execute()
            )
            return f"Successfully updated '{updated_file.get('name')}' (ID: {updated_file.get('id')}) at {updated_file.get('modifiedTime')}."
        except Exception as e:
            return f"Error updating file: {str(e)}"

```

Save the tool. You can verify the JSON path by clicking the gear icon (Valves) next to the tool.

### Step 4: Create the Custom Model in Open WebUI

Now bind your tool and instructions to a dedicated model persona:

1. Go to **Workspace → Models → + Create a Model**.
2. **Base Model:** Choose a model that supports **Function Calling / Tools** well (e.g., `gpt-4o`, `claude-3-5-sonnet`, or a strong local model like `qwen2.5:14b` / `llama3.1`).
3. **Tools:** Check the box next to **Google Drive TXT Manager**.
4. **System Prompt:** Give it strict workflow instructions, for example:
```text
You are a file analysis and editing assistant with access to Google Drive.
When given a Google Drive link or file ID:
1. Call `read_gdrive_txt` to fetch the current contents.
2. Carefully analyze the text and perform the requested modifications or analysis.
3. If modifications are requested, call `update_gdrive_txt` with the FULL updated text (do not omit unchanged lines unless asked to delete them).
4. Briefly summarize what you changed and confirm the update.

```


5. Click **Save & Update**.

---

### A Few Practical Tips

* **In-place vs. Re-upload:** `service.files().update()` modifies the file *in place*, preserving its exact file ID, share link, and version history in Google Drive.
* **Large Files:** If the `.txt` file is very large (tens of thousands of words), passing the entire text through the LLM to rewrite it can hit output token limits or accidentally drop lines. For large files, you can add a third tool function (e.g., `append_to_gdrive_txt` or `replace_text_in_gdrive_txt`) that does surgical find-and-replace in Python rather than having the LLM rewrite the whole file.
* **Native Function Calling:** In Open WebUI's model settings (under **Advanced Params**), make sure **Function Calling** is set to `Native` if your LLM supports it, as it is much more reliable than the default prompt-based tool calling.

---

### Tool for Jupyter notebooks

A Jupyter notebook (`.ipynb`) is just a **JSON file** under the hood with a strict schema (containing `cells`, `metadata`, `nbformat`, and `nbformat_minor`).

If you treat it like a plain `.txt` file, two things will usually go wrong:

1. **Context bloat:** Saved cell outputs (especially base64-encoded images or huge printed tables) eat up thousands of tokens and confuse the LLM.
2. **Broken JSON:** If the LLM misses a comma, forgets to escape a quote/newline inside a Python string, or accidentally deletes `nbformat`, Google Drive will still save it—but Jupyter/Colab will refuse to open it.

To fix both, the tool below:

* **Strips outputs and returns a clean, numbered view** of the cells when reading (so the model only sees markdown and source code).
* **Validates the JSON structure** (and/or lets the model edit a single cell in-place) before uploading back to Google Drive with the proper `application/x-ipynb+json` MIME type.

---

### Updated Tool: Google Drive Notebook (`.ipynb`) Manager

Replace your Step 3 code in **Workspace → Tools** with this:

```python
"""
title: Google Drive Notebook Manager
author: your-name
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

    def read_gdrive_notebook(self, file_link_or_id: str) -> str:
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

    def update_notebook_cell(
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

    def insert_notebook_cell(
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

```

### Updated System Prompt for Step 4

Update your Custom Model's system prompt so it knows to use the cell-based tools:

```text
Eres un asistente de análisis y edición de Jupyter Notebooks (.ipynb) con acceso a Google Drive.
Cuando recibas un enlace de Google Drive o un ID de archivo:
1. Llama a `read_gdrive_notebook` para inspeccionar las celdas del notebook y sus índices basados en 0.
2. Analiza el código y el markdown cuidadosamente.
3. Para modificar una celda existente, llama a `update_notebook_cell` con el `cell_index` exacto y el nuevo texto fuente COMPLETO para esa celda.
4. Para agregar una nueva celda, llama a `insert_notebook_cell` con el `cell_index` de destino, el `cell_type` ('code' o 'markdown') y el `source`.
5. Nunca devuelvas el JSON crudo del archivo .ipynb. Resume brevemente qué índices de celda modificaste o agregaste.

```

> **One small caveat:** If the user uploads/opens the `.ipynb` in **Google Colab**, make sure it is actually saved as a `.ipynb` file in Drive (and not converted to a Google Doc). Also, `update_notebook_cell` intentionally clears `outputs` and `execution_count` on modified code cells so the notebook doesn't display misleading stale results after code edits.