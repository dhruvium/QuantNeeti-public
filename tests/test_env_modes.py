"""Environment-mode parsing and worker call sites."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core import env  # noqa: E402


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("development", "development"),
        ("DEVELOPMENT", "development"),
        ("  development  ", "development"),
        ("production", "production"),
        (" Production ", "production"),
        ("staging", "staging"),
        ("", ""),
    ],
)
def test_flask_env_is_lowercased_and_stripped(monkeypatch, raw, expected):
    monkeypatch.setenv("FLASK_ENV", raw)
    assert env.flask_env() == expected


def test_flask_env_is_empty_when_unset(monkeypatch):
    monkeypatch.delenv("FLASK_ENV", raising=False)
    assert env.flask_env() == ""


def test_a_padded_production_is_still_production(monkeypatch):
    monkeypatch.setenv("FLASK_ENV", "production ")
    assert env.is_production() is True


def test_an_unknown_mode_is_neither_development_nor_production(monkeypatch):
    monkeypatch.setenv("FLASK_ENV", "staging")
    assert env.is_development() is False
    assert env.is_production() is False


@pytest.mark.parametrize("flag", ["", "1", "true", "yes", "anything"])
def test_embedded_workers_enabled(monkeypatch, flag):
    monkeypatch.setenv("WEB_EMBEDDED_WORKERS", flag)
    assert env.embedded_workers_enabled() is True


@pytest.mark.parametrize("flag", ["0", "false", "FALSE", "no", " No "])
def test_embedded_workers_disabled(monkeypatch, flag):
    monkeypatch.setenv("WEB_EMBEDDED_WORKERS", flag)
    assert env.embedded_workers_enabled() is False


def test_embedded_workers_defaults_on_when_unset(monkeypatch):
    monkeypatch.delenv("WEB_EMBEDDED_WORKERS", raising=False)
    assert env.embedded_workers_enabled() is True


@pytest.mark.parametrize(
    "flag", [None, "", "1", "true", "yes", "anything", "0", "false", "FALSE", "no", " No "]
)
def test_gunicorn_conf_agrees_with_core_env(monkeypatch, flag):
    if flag is None:
        monkeypatch.delenv("WEB_EMBEDDED_WORKERS", raising=False)
    else:
        monkeypatch.setenv("WEB_EMBEDDED_WORKERS", flag)

    spec = importlib.util.spec_from_file_location("_conf_under_test", ROOT / "gunicorn.conf.py")
    conf = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(conf)

    assert conf._embedded_workers_enabled() == env.embedded_workers_enabled()


@pytest.mark.parametrize(
    ("flag", "split"), [("0", True), ("no", True), ("1", False), ("", False)]
)
def test_split_mode_helpers_invert_core_env(monkeypatch, flag, split):
    from workers import news_worker

    monkeypatch.setenv("WEB_EMBEDDED_WORKERS", flag)
    assert news_worker._split_mode() is split
