"""Shared logging and secret redaction."""
import logging

import pytest

import toolkit_logging as tl

KEY = "lb_live_9f8e7d6c5b4a3210"


@pytest.fixture(autouse=True)
def _reset():
    tl._secrets.clear()
    yield
    tl._secrets.clear()
    tl.setup_logging()


def test_registered_secret_masked():
    tl.register_secret(KEY)
    assert KEY not in tl.redact(f"POST failed for key {KEY}")
    assert tl.MASK in tl.redact(f"POST failed for key {KEY}")


def test_short_and_placeholder_values_never_registered():
    tl.register_secret("ci")
    tl.register_secret("YOUR_API_KEY_HERE")
    tl.register_secret(None)
    assert tl._secrets == set()


@pytest.mark.parametrize("line", [
    '{"x-api-key": "abcdef123456", "Content-Type": "application/json"}',
    "x-api-key=abcdef123456",
    "Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.payload.sig",
    '"Authorization": "Bearer eyJhbGciOiJIUzI1NiJ9.payload.sig"',
    "token is Bearer eyJhbGciOiJIUzI1NiJ9.payload.sig ok",
])
def test_header_patterns_masked_without_registration(line):
    out = tl.redact(line)
    assert "abcdef123456" not in out
    assert "eyJhbGciOiJIUzI1NiJ9" not in out


def test_setup_logging_writes_redacted_run_log(tmp_path):
    tl.register_secret(KEY)
    log_path = tl.setup_logging(run_dir=str(tmp_path / "run1"))
    logging.getLogger("t").info("key=%s header %s", KEY, "Authorization: Bearer abc.def.ghi1")
    logging.getLogger("t").debug("debug line goes to file only")
    for h in logging.getLogger().handlers:
        h.flush()
    text = open(log_path, encoding="utf-8").read()
    assert KEY not in text and "abc.def.ghi1" not in text
    assert "debug line goes to file only" in text


def test_setup_logging_is_idempotent():
    tl.setup_logging()
    tl.setup_logging()
    ours = [h for h in logging.getLogger().handlers if getattr(h, tl._HANDLER_TAG, False)]
    assert len(ours) == 1


def test_setup_logging_keeps_foreign_handlers():
    foreign = logging.NullHandler()
    root = logging.getLogger()
    root.addHandler(foreign)
    try:
        tl.setup_logging()
        assert foreign in root.handlers
    finally:
        root.removeHandler(foreign)


def test_console_format_unchanged():
    tl.setup_logging()
    h = next(h for h in logging.getLogger().handlers if getattr(h, tl._HANDLER_TAG, False))
    assert h.formatter._fmt == "%(asctime)s  %(message)s"
    assert h.formatter.datefmt == "%H:%M:%S"


def test_malformed_args_do_not_crash():
    rec = logging.LogRecord("t", logging.INFO, __file__, 1, "%s %s", ("only-one",), None)
    assert tl.RedactingFilter().filter(rec) is True


def test_malformed_args_never_leak_secret(capsys):
    """A log call with too few %-args must not dump its raw args (logging's
    '--- Logging error ---' report goes to stderr)."""
    import io
    tl.register_secret(KEY)
    buf = io.StringIO()
    log = logging.getLogger("test.malformed")
    handler = logging.StreamHandler(buf)
    handler.addFilter(tl.RedactingFilter())
    log.addHandler(handler)
    log.propagate = False
    try:
        log.error("key=%s extra=%s", KEY)          # one arg for two placeholders
    finally:
        log.removeHandler(handler)
    err = capsys.readouterr().err
    assert KEY not in buf.getvalue()
    assert KEY not in err
    assert "Logging error" not in err
    assert "unformatted log args dropped" in buf.getvalue()


@pytest.mark.parametrize("token", ["abc.def.ghi", "ABC.DEF.GHI", "eyJhbGciOi.PaYLoAd_x-y~z+/=="])
def test_bare_bearer_masked_any_case(token):
    """Bearer pattern is (?i), so one A-Z range covers lowercase (SonarCloud: duplicate class)."""
    out = tl.redact(f"sent Bearer {token} upstream")
    assert token not in out
    assert out == f"sent Bearer {tl.MASK} upstream"


# ── URL credentials (log backstop) ──────────────────────────────

class TestUrlCredentials:

    @pytest.mark.parametrize("raw,clean", [
        ("cannot clone https://bob:s3cr3t@git.acme.com/acme/a.git",
         "cannot clone https://git.acme.com/acme/a.git"),
        ("repo https://x-access-token:ghp_abc123@github.com/acme/api failing",
         "repo https://github.com/acme/api failing"),
        ("ssh://git:tok@bb.acme.io:7999/proj/repo.git", "ssh://bb.acme.io:7999/proj/repo.git"),
    ])
    def test_url_userinfo_removed(self, raw, clean):
        assert tl.redact(raw) == clean

    @pytest.mark.parametrize("text", [
        "https://github.com/acme/api", "git@github.com:acme/api.git", "mail alice@example.com",
    ])
    def test_plain_urls_and_emails_unchanged(self, text):
        assert tl.redact(text) == text

    def test_filter_masks_url_credentials_in_records(self):
        rec = logging.LogRecord("t", logging.ERROR, __file__, 1, "reason: %s",
                                ("fatal: https://oauth2:glpat-xyz@gitlab.com/acme/a",), None)
        tl.RedactingFilter().filter(rec)
        assert "glpat-xyz" not in rec.getMessage() and "gitlab.com/acme/a" in rec.getMessage()
