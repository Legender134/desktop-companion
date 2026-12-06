"""Stable product identity for Desktop Companion 3.6.3."""

import os

PRODUCT_NAME = "桌面灵伴"
PRODUCT_VERSION = "3.6.3"
APP_IDENTIFIER = "DesktopCompanion"
SETTINGS_DIRECTORY = APP_IDENTIFIER
LOG_FILENAME = f"{APP_IDENTIFIER}.log"
DEFAULT_PET_ID = "shiyi"

DEFAULT_SERVER_URL = "http://47.98.123.93:47635"
SERVER_URL_ENV_VAR = "DESKTOP_COMPANION_SERVER_URL"


def resolve_server_url(explicit: str | None = None) -> str:
    """Resolve the update & feedback server base URL without trailing slash."""
    candidate = explicit if explicit is not None else os.environ.get(SERVER_URL_ENV_VAR, "")
    cleaned = candidate.strip().rstrip("/")
    return cleaned or DEFAULT_SERVER_URL
