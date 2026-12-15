"""Optional password gate for the web UI.

Password source (first match wins):
  1. ``AIRCO_PASSWORD`` environment variable
  2. ``web.password`` in config.yaml

When no password is configured the UI stays open (legacy LAN behaviour).
Sessions are cookie-based: the cookie value is an HMAC of a persistent
random secret kept in ``data/session_secret``, so logins survive restarts.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import os
import secrets
from pathlib import Path

LOGGER = logging.getLogger(__name__)

COOKIE_NAME = "airco_session"
SECRET_FILE = "session_secret"


class Auth:
    def __init__(self, config, data_dir: Path) -> None:
        self.password: str = (
            os.environ.get("AIRCO_PASSWORD") or getattr(config, "web_password", "") or ""
        )
        self.enabled = bool(self.password)
        self._token = ""
        if self.enabled:
            data_dir.mkdir(parents=True, exist_ok=True)
            path = data_dir / SECRET_FILE
            if path.exists():
                secret = path.read_text(encoding="utf-8").strip()
            else:
                secret = secrets.token_hex(32)
                path.write_text(secret, encoding="utf-8")
                try:
                    path.chmod(0o600)
                except OSError:
                    pass  # Windows / read-only fs
            self._token = hmac.new(secret.encode(), b"airco-session-v1", hashlib.sha256).hexdigest()
            self.token = self._token  # public: set as the session cookie value
            LOGGER.info("web UI login enabled (password from %s)",
                        "AIRCO_PASSWORD env" if os.environ.get("AIRCO_PASSWORD") else "config.yaml")
        else:
            self.token = ""

    def check_cookie(self, value: str | None) -> bool:
        if not self.enabled:
            return True
        return bool(value) and hmac.compare_digest(value, self._token)

    def check_password(self, candidate: str) -> bool:
        return bool(self.password) and hmac.compare_digest(candidate, self.password)