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

SERVICE_LIST_PHOTOS = "list_photos"
SERVICE_HIDE = "hide"
SERVICE_SHOW = "show"
SERVICE_DELETE_SENT = "delete_sent"
ATTR_OLDER_THAN = "older_than"
ATTR_SLOT = "slot"

# The first app version with /api/delete.
MIN_DELETE_VERSION = "0.2.0"
# The first app version with /api/photos, hide, show and a chosen send id.
MIN_PHOTOS_VERSION = "0.3.0"
PHOTOS_INTERVAL = 6  # hours
