"""Stable product identity for Desktop Companion 3.9.0."""

import os

PRODUCT_NAME = "桌面灵伴"
PRODUCT_VERSION = "3.9.0"
APP_IDENTIFIER = "DesktopCompanion"
DEFAULT_RELEASE_KEY_ID = "release-2026-01"
RELEASE_SIGNING_PUBLIC_KEYS: dict[str, str] = {
    "release-2026-01": "e3d818680e8b13cffe42270084ea3c70af0b74b652315c03a8655f6bec5097eb",
}
CATALOG_SIGNING_PUBLIC_KEYS: dict[str, str] = {
    # The publisher's current key also authorizes the domain-separated catalog format.
    "catalog-2026-01": RELEASE_SIGNING_PUBLIC_KEYS[DEFAULT_RELEASE_KEY_ID],
}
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
