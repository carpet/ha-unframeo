"""Constants for the Frameo (unframeo) integration."""

from __future__ import annotations

DOMAIN = "unframeo"

CONF_URL = "url"
CONF_TOKEN = "token"
CONF_INFO_INTERVAL = "info_interval"

DEFAULT_URL = "http://127.0.0.1:8766"
DEFAULT_INFO_INTERVAL = 60  # minutes
STATUS_INTERVAL = 60  # seconds

SERVICE_SEND = "send"
ATTR_FRAME = "frame"
ATTR_FILE = "file"
ATTR_URL = "url"
ATTR_CAMERA = "camera_entity_id"
ATTR_CAPTION = "caption"
ATTR_FIT = "fit"
ATTR_REPLACE = "replace"

SERVICE_DELETE = "delete"
ATTR_IDS = "ids"

# The first app version with /api/delete.
MIN_DELETE_VERSION = "0.2.0"
