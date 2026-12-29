"""
Shared configuration and secret resolution.

Replaces the copies of resolve_secrets() / _set_nested() / _SECRET_ENV_MAP
that used to live in both run.py and linearb_ops.py. Every entry point loads
config through load_config(path) so one config file per customer works via
--config PATH.

Execution modes
  auto   config file is the base; env vars override secrets when present (default)
  local  config file only; env vars ignored
  ci     env vars required for secrets marked required_in_ci
"""

import logging
import os
import sys

import yaml

from toolkit_logging import register_secret

logger = logging.getLogger(__name__)

DEFAULT_CONFIG_PATH = "config.yaml"

# (ENV_VAR_NAME, config key path, required_in_ci, is_secret)
SECRET_ENV_MAP = [
    ("LINEARB_API_KEY",      ("linearb_api_key",),                       True,  True),
    ("LINEARB_ORG_ID",       ("linearb_org_id",),                        False, False),
    ("SONAR_TOKEN",          ("connectors", "sonarqube", "token"),       False, True),
    ("SNYK_TOKEN",           ("connectors", "snyk", "token"),            False, True),
    ("SNYK_ORG_ID",          ("connectors", "snyk", "org_id"),           False, False),
    ("JENKINS_URL",          ("connectors", "jenkins", "url"),           False, False),
    ("JENKINS_USER",         ("connectors", "jenkins", "user"),          False, False),
    ("JENKINS_TOKEN",        ("connectors", "jenkins", "token"),         False, True),
    ("GITHUB_TOKEN",         ("connectors", "github_actions", "token"),  False, True),
]

# Backward-compatible 3-tuple view used by older code and tests
_SECRET_ENV_MAP = [(e, p, r) for e, p, r, _ in SECRET_ENV_MAP]


def _set_nested(d: dict, keys: tuple, value) -> None:
    for k in keys[:-1]:
        d = d.setdefault(k, {})
    d[keys[-1]] = value


def _get_nested(d: dict, keys: tuple):
    for k in keys:
        if not isinstance(d, dict) or k not in d:
            return None
        d = d[k]
    return d


def load_config(path: str = None, required: bool = True) -> dict:
    """
    Read a YAML config file. Returns {} for an empty file.
    Missing file: exit with a clear message when required, else return {}.
    """
    path = path or DEFAULT_CONFIG_PATH
    try:
        with open(path, encoding="utf-8") as f:
            cfg = yaml.safe_load(f) or {}
    except FileNotFoundError:
        if required:
            logger.error(f"Config file not found: {path}")
            sys.exit(1)
        return {}
    if not isinstance(cfg, dict):
        logger.error(f"Config file {path} must contain a YAML mapping at the top level")
        sys.exit(1)
    logger.debug(f"Loaded config from {path}")
    return cfg


def register_config_secrets(cfg: dict) -> None:
    """Tell the log redactor about every secret value present in cfg."""
    for _env, path, _req, is_secret in SECRET_ENV_MAP:
        if is_secret:
            register_secret(_get_nested(cfg, path))


def resolve_secrets(cfg: dict, mode: str = "auto") -> dict:
    """
    Overlay environment variables onto cfg for sensitive fields.

    local → no-op (config file is authoritative)
    auto  → silent overlay when env vars are present
    ci    → overlay + fail fast if required vars are missing
    Secret values are always registered for log redaction.
    """
    if mode == "local":
        logger.info("[mode:local] Using config file only — env vars ignored")
        register_config_secrets(cfg)
        return cfg

    if mode == "ci":
        logger.info("[mode:ci] Secrets must come from environment variables")
    else:
        logger.info("[mode:auto] config file base + env var overlay")

    missing = []
    for env_var, path, required_in_ci, _is_secret in SECRET_ENV_MAP:
        value = os.environ.get(env_var)
        if value:
            _set_nested(cfg, path, value)
            logger.info(f"  ✓ {env_var} loaded from environment")
        elif mode == "ci" and required_in_ci:
            missing.append(env_var)

    if missing:
        logger.error(
            "Running in --mode ci but required env vars are not set: " + ", ".join(missing)
        )
        sys.exit(1)

    register_config_secrets(cfg)
    return cfg


def add_config_argument(parser) -> None:
    """Add the standard --config PATH option to an argparse parser."""
    parser.add_argument(
        "--config", "-C",
        metavar="PATH",
        default=DEFAULT_CONFIG_PATH,
        help=f"Config file to use (default: {DEFAULT_CONFIG_PATH}). "
             "Keep one file per customer org.",
    )
