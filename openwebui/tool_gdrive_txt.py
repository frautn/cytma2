"""
title: Google Drive TXT Manager
author: EP (gemini)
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

    async def read_gdrive_txt(self, file_link_or_id: str) -> str:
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

    async def update_gdrive_txt(self, file_link_or_id: str, new_content: str) -> str:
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
                .update(
                    fileId=file_id, media_body=media, fields="id, name, modifiedTime"
                )
                .execute()
            )
            return f"Successfully updated '{updated_file.get('name')}' (ID: {updated_file.get('id')}) at {updated_file.get('modifiedTime')}."
        except Exception as e:
            return f"Error updating file: {str(e)}"
