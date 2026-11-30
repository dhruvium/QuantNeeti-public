"""Pins gunicorn worker sizing and the duplicate-sweep boot warning.

Regression guard: the default used to be ``min(2, cpu*2+1)``, which is exactly
2 on every machine — the CPU term was dead, and combined with embedded
background workers the whole site was capped at 8 concurrent requests.
"""
from __future__ import annotations

import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest

_ROOT = Path(__file__).resolve().parent.parent


def _load_config():
    spec = importlib.util.spec_from_file_location(
        "gunicorn_conf_under_test", _ROOT / "gunicorn.conf.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def conf(monkeypatch):
    monkeypatch.delenv("GUNICORN_WORKERS", raising=False)
    monkeypatch.delenv("GUNICORN_THREADS", raising=False)
    return _load_config()


def test_workers_scale_with_cpu_when_ram_is_known(conf, monkeypatch):
    monkeypatch.setattr(conf, "_total_ram_mb", lambda: 8192)
    monkeypatch.setattr(conf.multiprocessing, "cpu_count", lambda: 4)
    # by_cpu = 9, by_ram = 8192*0.5//250 = 16  -> 9
    assert conf._default_workers() == 9


def test_ram_is_the_binding_constraint_on_a_small_vm(conf, monkeypatch):
    monkeypatch.setattr(conf, "_total_ram_mb", lambda: 2048)
    monkeypatch.setattr(conf.multiprocessing, "cpu_count", lambda: 8)
    # by_cpu = 17, by_ram = 1024//250 = 4 -> 4 (never fewer than the old 2)
    assert conf._default_workers() == 4


def test_never_returns_less_than_one(conf, monkeypatch):
    monkeypatch.setattr(conf, "_total_ram_mb", lambda: 256)
    monkeypatch.setattr(conf.multiprocessing, "cpu_count", lambda: 1)
    assert conf._default_workers() >= 1


def test_unknown_ram_falls_back_conservatively(conf, monkeypatch):
    """Windows/unknown platforms keep the historical default rather than guessing."""
    monkeypatch.setattr(conf, "_total_ram_mb", lambda: None)
    assert conf._default_workers() == 2


def test_explicit_env_override_wins(monkeypatch):
    monkeypatch.setenv("GUNICORN_WORKERS", "7")
    monkeypatch.setenv("GUNICORN_THREADS", "2")
    conf = _load_config()
    assert conf.workers == 7
    assert conf.threads == 2


def test_defaults_are_positive_integers(conf):
    assert isinstance(conf.workers, int) and conf.workers >= 1
    assert isinstance(conf.threads, int) and conf.threads >= 1


def test_blank_value_means_unset(monkeypatch):
    """.env.example documents these commented-out, but a bare `NAME=` on a real
    host must not abort the boot (int("") raises ValueError)."""
    monkeypatch.setenv("GUNICORN_WORKERS", "")
    monkeypatch.setenv("GUNICORN_THREADS", "  ")
    conf = _load_config()
    assert conf.workers == conf._default_workers()
    assert conf.threads == 4


def test_non_numeric_value_fails_the_boot(monkeypatch):
    """A typo should stop the boot rather than be silently swallowed."""
    monkeypatch.setenv("GUNICORN_WORKERS", "eight")
    with pytest.raises(ValueError):
        _load_config()


# duplicate-sweep warning
# app.py starts every background sweep as a process-local thread, so N workers
# means N copies of each sweep. gunicorn.conf.py is the only place both the
# worker count and WEB_EMBEDDED_WORKERS are visible, so the warning lives there.

class _RecordingServer:
    def __init__(self):
        self.warnings = []

    @property
    def log(self):
        return SimpleNamespace(warning=lambda *a, **k: self.warnings.append(a))


@pytest.mark.parametrize(
    ("workers", "flag"),
    [
        (3, None),        # default: embedded workers on
        (2, "1"),
        (4, "true"),
    ],
)
def test_multi_worker_with_embedded_workers_warns(conf, monkeypatch, workers, flag):
    monkeypatch.setattr(conf, "workers", workers)
    if flag is None:
        monkeypatch.delenv("WEB_EMBEDDED_WORKERS", raising=False)
    else:
        monkeypatch.setenv("WEB_EMBEDDED_WORKERS", flag)
    server = _RecordingServer()
    conf.on_starting(server)
    assert len(server.warnings) == 1, "exactly one warning per boot"
    # Logging is lazy: the tuple is (template, *args). Rendering it here also
    # catches a placeholder/argument mismatch, which would otherwise surface
    # only at boot on a real host.
    template, *fmt_args = server.warnings[0]
    rendered = template % tuple(fmt_args)
    assert "will run %d times" % workers in rendered


@pytest.mark.parametrize(
    ("workers", "flag"),
    [
        (1, None),      # single worker: sweeps run once, correct as-is
        (3, "0"),       # split deployment: dedicated worker container
        (3, "false"),
        (8, "no"),
    ],
)
def test_no_warning_when_topology_is_correct(conf, monkeypatch, workers, flag):
    monkeypatch.setattr(conf, "workers", workers)
    if flag is None:
        monkeypatch.delenv("WEB_EMBEDDED_WORKERS", raising=False)
    else:
        monkeypatch.setenv("WEB_EMBEDDED_WORKERS", flag)
    server = _RecordingServer()
    conf.on_starting(server)
    assert server.warnings == []


@pytest.mark.parametrize("flag", ["0", "false", "FALSE", "no", " No "])
def test_embedded_workers_disabled_variants(conf, monkeypatch, flag):
    """Mirrors app.py's own read: case- and whitespace-insensitive."""
    monkeypatch.setenv("WEB_EMBEDDED_WORKERS", flag)
    assert conf._embedded_workers_enabled() is False


@pytest.mark.parametrize("flag", ["", "1", "true", "yes", "anything"])
def test_embedded_workers_enabled_variants(conf, monkeypatch, flag):
    monkeypatch.setenv("WEB_EMBEDDED_WORKERS", flag)
    assert conf._embedded_workers_enabled() is True


def test_embedded_workers_enabled_defaults_on_when_unset(conf, monkeypatch):
    monkeypatch.delenv("WEB_EMBEDDED_WORKERS", raising=False)
    assert conf._embedded_workers_enabled() is True