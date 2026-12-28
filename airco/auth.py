"""Password gate for the web UI.

There is no open mode: a fresh install has no password configured, so on
first start a strong one-time password is generated, printed to the log
exactly once and persisted in ``data/web_password``. The owner logs in
with it and replaces it in the UI (Manage → Login & security). Password
source (first match wins):

  1. ``AIRCO_PASSWORD`` environment variable
  2. ``web.password`` in config.yaml
  3. the generated one-time password in ``data/web_password``

If the data dir is unwritable nothing can be persisted: a new password is
generated on every start (and logged every time) instead of failing.

Sessions are cookie-based: the cookie value is an HMAC of a persistent
random secret in ``data/session_secret`` *and* of the current password,
so changing or resetting the password invalidates every existing session
— all devices, including the one that made the change, must log in again.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import os
import secrets
import string
from pathlib import Path

LOGGER = logging.getLogger(__name__)

COOKIE_NAME = "airco_session"
SECRET_FILE = "session_secret"
GENERATED_PASSWORD_FILE = "web_password"
_TOKEN_VERSION = "airco-session-v2"

_SOURCES = {"env": "AIRCO_PASSWORD env", "config": "config.yaml",
            "onetime": "generated one-time password"}


class Auth:
    def __init__(self, config, data_dir: Path) -> None:
        env = os.environ.get("AIRCO_PASSWORD") or ""
        cfg = getattr(config, "web_password", "") or ""
        if env:
            self.password: str = env
            self.source = "env"
        elif cfg:
            self.password = cfg
            self.source = "config"
        else:
            self.password, self.source = self._generated(data_dir)
        self.enabled = bool(self.password)

        self._secret = ""
        if self.enabled:
            try:
                data_dir.mkdir(parents=True, exist_ok=True)
            except OSError:
                pass  # unwritable data dir — the secret write below copes
            path = data_dir / SECRET_FILE
            if path.exists():
                try:
                    self._secret = path.read_text(encoding="utf-8").strip()
                except OSError as exc:
                    LOGGER.warning("could not read session secret (%s)", exc)
            if not self._secret:
                self._secret = secrets.token_hex(32)
                try:
                    path.write_text(self._secret, encoding="utf-8")
                    try:
                        path.chmod(0o600)
                    except OSError:
                        pass  # Windows / read-only fs
                except OSError as exc:
                    LOGGER.warning(
                        "session secret not writable (%s) — login sessions will "
                        "not survive a restart; check ownership of %s", exc, data_dir
                    )
            self._recompute_token()
            LOGGER.info("web UI login enabled (password from %s)", _SOURCES[self.source])

    def _generated(self, data_dir: Path) -> tuple[str, str]:
        """The persisted one-time password, generating it on first start."""
        path = data_dir / GENERATED_PASSWORD_FILE
        try:
            if path.exists():
                pw = path.read_text(encoding="utf-8").strip()
                if pw:
                    return pw, "onetime"
        except OSError as exc:
            LOGGER.warning("could not read generated password (%s)", exc)
        pw = "".join(secrets.choice(string.ascii_letters + string.digits)
                     for _ in range(20))
        try:
            data_dir.mkdir(parents=True, exist_ok=True)
            path.write_text(pw, encoding="utf-8")
            try:
                path.chmod(0o600)
            except OSError:
                pass  # Windows / read-only fs
        except OSError as exc:
            LOGGER.warning(
                "generated password not writable (%s) — a new one is generated "
                "on every start; check ownership of %s", exc, data_dir
            )
        # Printed exactly once, at generation: later log exports (a common
        # debugging habit) stay safe to share.
        LOGGER.warning(
            "no web password configured — one-time setup password: %s — log in "
            "with it and set your own (Manage → Login & security), or set "
            "AIRCO_PASSWORD / web.password in config.yaml instead.", pw
        )
        return pw, "onetime"

    def _recompute_token(self) -> None:
        # the password is part of the token: changing it invalidates sessions
        self._token = hmac.new(
            self._secret.encode(), f"{_TOKEN_VERSION}:{self.password}".encode(),
            hashlib.sha256,
        ).hexdigest()
        self.token = self._token  # public: set as the session cookie value

    def check_cookie(self, value: str | None) -> bool:
        if not self.enabled:
            return True
        return bool(value) and hmac.compare_digest(value, self._token)

    def check_password(self, candidate: str) -> bool:
        return bool(self.password) and hmac.compare_digest(candidate, self.password)

    def set_password(self, new: str) -> None:
        """Adopt a new password and invalidate every existing session."""
        self.password = new
        self.source = "config"
        self._recompute_token()
