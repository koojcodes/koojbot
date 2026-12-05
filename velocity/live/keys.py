"""Load Polymarket US API credentials at go-live time.

The key id and secret come from the environment or the macOS Keychain.
They are never read from a file in the repo, and log lines are scrubbed
before they are emitted.
"""

from __future__ import annotations

import logging
import os
import subprocess
from typing import Sequence

log = logging.getLogger("velocity.live")

ENV_KEY_ID = "VELOCITY_PMUS_KEY_ID"
ENV_SECRET = "VELOCITY_PMUS_SECRET_KEY"
KEYCHAIN_SERVICE = "velocity.polymarket.us"
KEYCHAIN_KEY_ID = "key-id"
KEYCHAIN_SECRET = "secret-key"
_MIN_REDACT = 8


class KeyLoadError(Exception):
    """Credentials could not be loaded. The message never includes the secret."""


class Credentials:
    """In-memory key material. ``repr`` is redacted."""

    def __init__(self, key_id: str, secret: str) -> None:
        self.key_id = key_id
        self.secret = secret

    def __repr__(self) -> str:
        return "Credentials(redacted)"

    def __str__(self) -> str:
        return "Credentials(redacted)"


class _RedactFilter(logging.Filter):
    """Replace known secrets in any record emitted on ``velocity.live``."""

    def __init__(self, secrets: Sequence[str]) -> None:
        super().__init__()
        self._secrets = [item for item in secrets if item and len(item) >= _MIN_REDACT]

    def filter(self, record: logging.LogRecord) -> bool:
        cleaned = redact(record.getMessage(), self._secrets)
        record.msg = cleaned
        record.args = ()
        record.message = cleaned
        return True


def redact(text: str, secrets: Sequence[str]) -> str:
    """Replace each long secret with a placeholder."""
    cleaned = text
    for secret in secrets:
        if secret and len(secret) >= _MIN_REDACT:
            cleaned = cleaned.replace(secret, "[redacted]")
    return cleaned


def install_redaction(values: Sequence[str]) -> None:
    """Scrub these values from later ``velocity.live`` log records."""
    log.addFilter(_RedactFilter(values))


def load_keys() -> Credentials:
    """Read credentials now. Call this only when a profile is going live."""
    key_id = os.environ.get(ENV_KEY_ID, "")
    secret = os.environ.get(ENV_SECRET, "")
    if key_id or secret:
        if not key_id or not secret:
            raise KeyLoadError("incomplete env credentials")
        creds = Credentials(key_id.strip(), secret.strip())
    else:
        creds = Credentials(
            _keychain_get(KEYCHAIN_KEY_ID),
            _keychain_get(KEYCHAIN_SECRET),
        )
    install_redaction((creds.key_id, creds.secret))
    return creds


def _keychain_get(account: str) -> str:
    command = [
        "security",
        "find-generic-password",
        "-s",
        KEYCHAIN_SERVICE,
        "-a",
        account,
        "-w",
    ]
    try:
        completed = subprocess.run(
            command,
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        raise KeyLoadError("keychain unavailable")
    if completed.returncode != 0:
        raise KeyLoadError("keychain item missing")
    value = (completed.stdout or "").strip()
    if not value:
        raise KeyLoadError("keychain item missing")
    return value
