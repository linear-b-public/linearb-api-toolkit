"""
Shared logging setup for every toolkit entry point.

- One place to configure logging instead of a basicConfig() call per script.
- Console handler keeps the existing look: "HH:MM:SS  message" at INFO.
- Optional run log file at DEBUG when a run directory is given.
- A redaction filter masks secrets in every record, on every handler:
    * values registered with register_secret() (API keys, tokens)
    * x-api-key / Authorization header values
    * "Bearer <token>" strings
"""

from __future__ import annotations

import logging
import os
import re
import threading

CONSOLE_FORMAT = "%(asctime)s  %(message)s"
FILE_FORMAT = "%(asctime)s  %(levelname)-7s %(name)s  %(message)s"
DATE_FORMAT = "%H:%M:%S"
MASK = "***REDACTED***"
_MIN_SECRET_LEN = 8          # never mask short strings like "ci" or "true"

_secrets: set[str] = set()
_lock = threading.Lock()

_PATTERNS = [
    # "x-api-key": "abc", x-api-key=abc, x-api-key: abc
    (re.compile(r"(?i)(x-api-key['\"]?\s*[:=]\s*['\"]?)([^\s'\",}]+)"), r"\1" + MASK),
    # Authorization: Bearer abc / "Authorization": "Bearer abc"
    (re.compile(r"(?i)(authorization['\"]?\s*[:=]\s*['\"]?)(bearer\s+)?([^\s'\",}]+)"),
     lambda m: m.group(1) + (m.group(2) or "") + MASK),
    # bare "Bearer abc.def.ghi"
    (re.compile(r"(?i)\b(bearer\s+)([A-Z0-9\-._~+/]+=*)"), r"\1" + MASK),   # (?i) covers a-z
    # Credentials inside any URL, whatever message it's in (user input or API text):
    # https://user:token@host/… → https://host/…  (same rule as toolkit_repos.redact)
    (re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)[^/@\s]+@"), r"\1"),
]


def register_secret(value) -> None:
    """Mask this exact value in all future log output."""
    if isinstance(value, str):
        value = value.strip()
        if len(value) >= _MIN_SECRET_LEN and not value.startswith("YOUR_"):
            with _lock:
                _secrets.add(value)


def redact(text: str) -> str:
    """Return text with registered secrets, auth header values and URL credentials masked."""
    if not text:
        return text
    with _lock:
        known = sorted(_secrets, key=len, reverse=True)
    for s in known:
        if s in text:
            text = text.replace(s, MASK)
    for pattern, repl in _PATTERNS:
        text = pattern.sub(repl, text)
    return text


class RedactingFilter(logging.Filter):
    """Formats the record message once, redacts it, and freezes it."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:
            # Malformed %-args: the handler would fail too, and logging's error
            # dump prints the raw args (secrets included). Freeze as plain text.
            message = f"{record.msg} (unformatted log args dropped)"
            record.args = None
        record.msg = redact(message)
        record.args = None
        return True


_HANDLER_TAG = "_linearb_toolkit_handler"


def setup_logging(run_dir: str = None, level: int = logging.INFO) -> str | None:
    """
    Configure the root logger. Safe to call more than once: handlers added by a
    previous call are replaced, handlers added by anything else are left alone.

    Args:
        run_dir: if given, also write DEBUG logs to <run_dir>/run.log
        level:   console level (default INFO)

    Returns:
        Path of the run log file, or None when no run_dir was given.
    """
    root = logging.getLogger()
    for h in list(root.handlers):
        if getattr(h, _HANDLER_TAG, False):
            root.removeHandler(h)
            h.close()

    redactor = RedactingFilter()

    console = logging.StreamHandler()
    console.setLevel(level)
    console.setFormatter(logging.Formatter(CONSOLE_FORMAT, DATE_FORMAT))
    console.addFilter(redactor)
    setattr(console, _HANDLER_TAG, True)
    root.addHandler(console)

    log_path = None
    if run_dir:
        os.makedirs(run_dir, exist_ok=True)
        log_path = os.path.join(run_dir, "run.log")
        fh = logging.FileHandler(log_path, encoding="utf-8")
        fh.setLevel(logging.DEBUG)
        fh.setFormatter(logging.Formatter(FILE_FORMAT, "%Y-%m-%d %H:%M:%S"))
        fh.addFilter(redactor)
        setattr(fh, _HANDLER_TAG, True)
        root.addHandler(fh)

    root.setLevel(logging.DEBUG if run_dir else level)
    # requests/urllib3 can log full URLs and headers at DEBUG — keep them quiet
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    return log_path
