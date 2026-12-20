"""Google OAuth credential loading, refreshing and persistence."""

from __future__ import annotations

import json
import logging
import os
import threading
from pathlib import Path

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow

from .config import Config
from .errors import AuthenticationError

logger = logging.getLogger(__name__)
_AUTH_LOCK = threading.Lock()


def load_credentials(config: Config) -> Credentials:
    """Return valid Google credentials, authorizing in the browser if needed."""
    with _AUTH_LOCK:
        return _load_credentials_unlocked(config)


def _load_credentials_unlocked(config: Config) -> Credentials:
    credentials: Credentials | None = None

    if config.token_file.exists():
        try:
            stored = json.loads(config.token_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            stored = None

        if isinstance(stored, dict) and set(config.scopes).issubset(set(stored.get("scopes") or [])):
            credentials = Credentials.from_authorized_user_info(stored, list(config.scopes))
        elif stored is not None:
            logger.info("Stored token lacks the required permissions; authorization is required.")

    if not credentials or not credentials.valid:
        if credentials and credentials.expired and credentials.refresh_token:
            logger.info("Refreshing Google access token...")
            credentials.refresh(Request())
        else:
            if not config.credentials_file.exists():
                raise AuthenticationError(
                    f"Google OAuth client file not found: {config.credentials_file}. "
                    "Download the Desktop app client secret from Google Cloud and save it there."
                )
            logger.info("Starting browser authorization flow...")
            flow = InstalledAppFlow.from_client_secrets_file(
                str(config.credentials_file), list(config.scopes)
            )
            credentials = flow.run_local_server(port=0)
        _save_token(config.token_file, credentials)

    return credentials


def _save_token(token_file: Path, credentials: Credentials) -> None:
    token_file.parent.mkdir(parents=True, exist_ok=True)
    token_file.write_text(credentials.to_json(), encoding="utf-8")
    os.chmod(token_file, 0o600)
