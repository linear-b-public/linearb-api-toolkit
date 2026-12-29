"""Shared config and secret resolution."""
import logging

import pytest

import toolkit_config as tc
import toolkit_logging as tl


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for env, *_ in tc.SECRET_ENV_MAP:
        monkeypatch.delenv(env, raising=False)


def test_single_secret_map_shared_by_both_clis():
    import linearb_ops
    import run
    assert run.resolve_secrets is tc.resolve_secrets
    assert linearb_ops.resolve_secrets is tc.resolve_secrets
    assert run._SECRET_ENV_MAP is tc._SECRET_ENV_MAP


def test_reserved_entries_for_later_specs():
    envs = {e for e, *_ in tc.SECRET_ENV_MAP}
    assert "GITHUB_TOKEN" in envs


def test_load_config_custom_path(tmp_path):
    p = tmp_path / "acme.yaml"
    p.write_text("linearb_api_key: abc12345678\nlinearb_org_id: '42'\n")
    cfg = tc.load_config(str(p))
    assert cfg["linearb_org_id"] == "42"


def test_load_config_empty_file_returns_dict(tmp_path):
    p = tmp_path / "empty.yaml"
    p.write_text("")
    assert tc.load_config(str(p)) == {}


def test_load_config_missing_required_exits(tmp_path):
    with pytest.raises(SystemExit):
        tc.load_config(str(tmp_path / "nope.yaml"))


def test_load_config_missing_optional_returns_empty(tmp_path):
    assert tc.load_config(str(tmp_path / "nope.yaml"), required=False) == {}


def test_load_config_rejects_non_mapping(tmp_path):
    p = tmp_path / "list.yaml"
    p.write_text("- a\n- b\n")
    with pytest.raises(SystemExit):
        tc.load_config(str(p))


def test_auto_mode_env_overrides_config(monkeypatch):
    monkeypatch.setenv("LINEARB_API_KEY", "env-key-123456")
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_abcdefgh1234")
    cfg = tc.resolve_secrets({"linearb_api_key": "file-key-123456"}, "auto")
    assert cfg["linearb_api_key"] == "env-key-123456"
    assert cfg["connectors"]["github_actions"]["token"] == "ghp_abcdefgh1234"


def test_local_mode_ignores_env(monkeypatch):
    monkeypatch.setenv("LINEARB_API_KEY", "env-key-123456")
    cfg = tc.resolve_secrets({"linearb_api_key": "file-key-123456"}, "local")
    assert cfg["linearb_api_key"] == "file-key-123456"


def test_ci_mode_requires_api_key():
    with pytest.raises(SystemExit):
        tc.resolve_secrets({}, "ci")


def test_resolved_secrets_are_redacted_in_logs(monkeypatch, caplog):
    monkeypatch.setenv("LINEARB_API_KEY", "super-secret-key-999")
    tc.resolve_secrets({}, "auto")
    assert "super-secret-key-999" not in tl.redact("calling with super-secret-key-999")


def test_org_id_is_not_treated_as_secret():
    tc.register_config_secrets({"linearb_org_id": "903799000"})
    assert tl.redact("org 903799000") == "org 903799000"


@pytest.mark.parametrize("script", ["run", "linearb_ops", "wizard", "preview_mapping"])
def test_every_cli_accepts_config_flag(script, monkeypatch):
    import argparse
    import importlib
    mod = importlib.import_module(script)
    captured = {}

    def fake_parse(self, *a, **k):
        captured["opts"] = [o for act in self._actions for o in act.option_strings]
        raise SystemExit(0)

    monkeypatch.setattr(argparse.ArgumentParser, "parse_args", fake_parse)
    with pytest.raises(SystemExit):
        mod.main()
    assert "--config" in captured["opts"]
