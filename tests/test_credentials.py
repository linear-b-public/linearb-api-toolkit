"""
tests/test_credentials.py
━━━━━━━━━━━━━━━━━━━━━━━━━
Pillar: Security
Tests for credential loading, storage, and priority resolution.

Key invariants:
  - API key is NEVER written to config.yaml (only to .env which is gitignored).
  - API key is NEVER echoed to the terminal (getpass must be used, not input).
  - .env is listed in .gitignore.
  - Priority order: env var > .env file > config.yaml.
  - Empty API key causes immediate exit (sys.exit(1)), not silent failure.
  - _save_env_vars never duplicates a key in .env.
  - .env comments and blank lines are preserved on update.
"""

import os
import sys
import pytest
from unittest.mock import patch
import wizard


# ── Helpers ────────────────────────────────────────────────────────────────────

def set_env_path(tmp_path, monkeypatch=None):
    """Point wizard.ENV_PATH at a temp .env file."""
    env_file = tmp_path / ".env"
    original = wizard.ENV_PATH
    wizard.ENV_PATH = str(env_file)
    return env_file, original


def restore_env_path(original):
    wizard.ENV_PATH = original


# ── _load_env_file ─────────────────────────────────────────────────────────────

class TestLoadEnvFile:

    def test_returns_empty_dict_when_no_env_file(self, tmp_path):
        env_file, original = set_env_path(tmp_path)
        try:
            result = wizard._load_env_file()
            assert result == {}
        finally:
            restore_env_path(original)

    def test_parses_key_value_pairs(self, tmp_path):
        env_file, original = set_env_path(tmp_path)
        env_file.write_text("LINEARB_API_KEY=mykey\nLINEARB_ORG_ID=456\n")
        try:
            result = wizard._load_env_file()
            assert result["LINEARB_API_KEY"] == "mykey"
            assert result["LINEARB_ORG_ID"] == "456"
        finally:
            restore_env_path(original)

    def test_ignores_comment_lines(self, tmp_path):
        env_file, original = set_env_path(tmp_path)
        env_file.write_text("# this is a comment\nLINEARB_API_KEY=mykey\n")
        try:
            result = wizard._load_env_file()
            assert list(result.keys()) == ["LINEARB_API_KEY"]
        finally:
            restore_env_path(original)

    def test_ignores_blank_lines(self, tmp_path):
        env_file, original = set_env_path(tmp_path)
        env_file.write_text("\n\nLINEARB_API_KEY=mykey\n\n")
        try:
            result = wizard._load_env_file()
            assert result == {"LINEARB_API_KEY": "mykey"}
        finally:
            restore_env_path(original)

    def test_handles_windows_bom_encoding(self, tmp_path):
        env_file, original = set_env_path(tmp_path)
        env_file.write_bytes(b"\xef\xbb\xbfLINEARB_API_KEY=mykey\n")
        try:
            result = wizard._load_env_file()
            assert result.get("LINEARB_API_KEY") == "mykey"
        finally:
            restore_env_path(original)

    def test_value_with_equals_sign_preserved(self, tmp_path):
        """Values containing '=' should not be split."""
        env_file, original = set_env_path(tmp_path)
        env_file.write_text("TOKEN=abc=def==\n")
        try:
            result = wizard._load_env_file()
            assert result["TOKEN"] == "abc=def=="
        finally:
            restore_env_path(original)


# ── _save_env_vars ─────────────────────────────────────────────────────────────

class TestSaveEnvVars:

    def test_creates_env_file_if_not_exists(self, tmp_path):
        env_file, original = set_env_path(tmp_path)
        try:
            wizard._save_env_vars({"LINEARB_API_KEY": "mykey"})
            assert env_file.exists()
            assert "LINEARB_API_KEY=mykey" in env_file.read_text()
        finally:
            restore_env_path(original)

    def test_updates_existing_key_in_place(self, tmp_path):
        env_file, original = set_env_path(tmp_path)
        env_file.write_text("LINEARB_API_KEY=oldkey\nOTHER=keep\n")
        try:
            wizard._save_env_vars({"LINEARB_API_KEY": "newkey"})
            content = env_file.read_text()
            assert "LINEARB_API_KEY=newkey" in content
            assert "LINEARB_API_KEY=oldkey" not in content
            assert "OTHER=keep" in content
        finally:
            restore_env_path(original)

    def test_does_not_duplicate_existing_key(self, tmp_path):
        """Security: no duplicate key entries — old value must be replaced, not appended."""
        env_file, original = set_env_path(tmp_path)
        env_file.write_text("LINEARB_API_KEY=oldkey\n")
        try:
            wizard._save_env_vars({"LINEARB_API_KEY": "newkey"})
            content = env_file.read_text()
            assert content.count("LINEARB_API_KEY=") == 1
        finally:
            restore_env_path(original)

    def test_appends_new_key_to_existing_file(self, tmp_path):
        env_file, original = set_env_path(tmp_path)
        env_file.write_text("EXISTING=value\n")
        try:
            wizard._save_env_vars({"LINEARB_API_KEY": "mykey"})
            content = env_file.read_text()
            assert "EXISTING=value" in content
            assert "LINEARB_API_KEY=mykey" in content
        finally:
            restore_env_path(original)

    def test_preserves_comment_lines(self, tmp_path):
        env_file, original = set_env_path(tmp_path)
        env_file.write_text("# My secrets — do not commit\nLINEARB_API_KEY=old\n")
        try:
            wizard._save_env_vars({"LINEARB_API_KEY": "new"})
            assert "# My secrets" in env_file.read_text()
        finally:
            restore_env_path(original)

    def test_saves_multiple_keys_at_once(self, tmp_path):
        env_file, original = set_env_path(tmp_path)
        try:
            wizard._save_env_vars({"LINEARB_API_KEY": "key1", "LINEARB_ORG_ID": "42"})
            content = env_file.read_text()
            assert "LINEARB_API_KEY=key1" in content
            assert "LINEARB_ORG_ID=42" in content
        finally:
            restore_env_path(original)


# ── _ensure_credentials — priority resolution ──────────────────────────────────

class TestEnsureCredentialsPriority:

    def test_env_var_takes_priority_over_config(self, tmp_path, monkeypatch):
        """Security: live env var must win over stale config.yaml value."""
        monkeypatch.setenv("LINEARB_API_KEY", "env-var-key")
        monkeypatch.setattr("builtins.input", lambda _: "")
        env_file, original = set_env_path(tmp_path)
        try:
            cfg = wizard._ensure_credentials({"linearb_api_key": "config-key"})
            assert cfg["linearb_api_key"] == "env-var-key"
        finally:
            restore_env_path(original)

    def test_env_file_used_when_no_env_var(self, tmp_path, monkeypatch):
        monkeypatch.delenv("LINEARB_API_KEY", raising=False)
        monkeypatch.setattr("builtins.input", lambda _: "")
        env_file, original = set_env_path(tmp_path)
        env_file.write_text("LINEARB_API_KEY=dotenv-key\n")
        try:
            cfg = wizard._ensure_credentials({})
            assert cfg["linearb_api_key"] == "dotenv-key"
        finally:
            restore_env_path(original)

    def test_config_yaml_used_as_last_resort(self, tmp_path, monkeypatch):
        monkeypatch.delenv("LINEARB_API_KEY", raising=False)
        monkeypatch.setattr("builtins.input", lambda _: "")
        env_file, original = set_env_path(tmp_path)
        # No .env file, no env var — only config.yaml
        try:
            cfg = wizard._ensure_credentials({"linearb_api_key": "config-key"})
            assert cfg["linearb_api_key"] == "config-key"
        finally:
            restore_env_path(original)


# ── _ensure_credentials — security invariants ─────────────────────────────────

class TestEnsureCredentialsSecurity:

    def test_credentials_saved_to_env_not_config_yaml(self, tmp_path, monkeypatch):
        """SECURITY: API key must NEVER be written to config.yaml."""
        monkeypatch.delenv("LINEARB_API_KEY", raising=False)
        monkeypatch.delenv("LINEARB_ORG_ID", raising=False)

        env_file, original_env = set_env_path(tmp_path)
        config_file = tmp_path / "config.yaml"
        config_file.write_text("linearb_api_key: ''\nlinearb_org_id: ''\n")
        original_cfg = wizard.CONFIG_PATH
        wizard.CONFIG_PATH = str(config_file)

        try:
            with patch("getpass.getpass", return_value="secret-api-key"), \
                 patch("builtins.input", return_value=""):
                wizard._ensure_credentials({})

            # Key MUST be in .env
            assert "secret-api-key" in env_file.read_text()
            # Key must NOT appear in config.yaml
            assert "secret-api-key" not in config_file.read_text()
        finally:
            restore_env_path(original_env)
            wizard.CONFIG_PATH = original_cfg

    def test_api_key_uses_getpass_not_input(self, tmp_path, monkeypatch):
        """SECURITY: API key prompt must use getpass (masked) not input (echoed)."""
        monkeypatch.delenv("LINEARB_API_KEY", raising=False)
        env_file, original = set_env_path(tmp_path)
        try:
            with patch("getpass.getpass", return_value="mykey") as mock_gp, \
                 patch("builtins.input", return_value="") as mock_input:
                wizard._ensure_credentials({})
            mock_gp.assert_called_once()
        finally:
            restore_env_path(original)

    def test_api_key_not_echoed_to_stdout(self, tmp_path, monkeypatch, capsys):
        """SECURITY: the API key value must never appear in terminal output."""
        monkeypatch.delenv("LINEARB_API_KEY", raising=False)
        secret = "ultra-secret-key-abc-xyz-99999"
        env_file, original = set_env_path(tmp_path)
        try:
            with patch("getpass.getpass", return_value=secret), \
                 patch("builtins.input", return_value=""):
                wizard._ensure_credentials({})
            out = capsys.readouterr().out
            assert secret not in out
        finally:
            restore_env_path(original)

    def test_empty_api_key_causes_exit(self, tmp_path, monkeypatch):
        """SECURITY: empty API key must cause sys.exit(1), not silent continuation."""
        monkeypatch.delenv("LINEARB_API_KEY", raising=False)
        env_file, original = set_env_path(tmp_path)
        try:
            with patch("getpass.getpass", return_value=""), \
                 pytest.raises(SystemExit) as exc_info:
                wizard._ensure_credentials({})
            assert exc_info.value.code == 1
        finally:
            restore_env_path(original)

    def test_whitespace_only_api_key_causes_exit(self, tmp_path, monkeypatch):
        """SECURITY: whitespace-only key should be treated as empty."""
        monkeypatch.delenv("LINEARB_API_KEY", raising=False)
        env_file, original = set_env_path(tmp_path)
        try:
            with patch("getpass.getpass", return_value="   "), \
                 pytest.raises(SystemExit):
                wizard._ensure_credentials({})
        finally:
            restore_env_path(original)

    def test_placeholder_api_key_in_config_triggers_prompt(self, tmp_path, monkeypatch):
        """Config placeholder values (YOUR_*) must not be accepted as real keys."""
        monkeypatch.delenv("LINEARB_API_KEY", raising=False)
        env_file, original = set_env_path(tmp_path)
        try:
            with patch("getpass.getpass", return_value="real-key") as mock_gp, \
                 patch("builtins.input", return_value=""):
                wizard._ensure_credentials({"linearb_api_key": "YOUR_LINEARB_API_KEY"})
            mock_gp.assert_called_once()
        finally:
            restore_env_path(original)


# ── Gitignore security check ───────────────────────────────────────────────────

class TestGitignoreSecurity:

    def test_env_file_is_listed_in_gitignore(self):
        """SECURITY: .env must be gitignored so credentials can't be accidentally committed."""
        gitignore = os.path.join(os.path.dirname(__file__), "..", ".gitignore")
        with open(gitignore) as f:
            content = f.read()
        assert ".env" in content, (
            ".env is not listed in .gitignore — credentials could be committed to git"
        )
