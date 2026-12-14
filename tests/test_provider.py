"""Provider classification and requirement checks, without needing Hermes to be importable."""

import sys
import types

import pytest


try:  # real Hermes when the plugin is tested inside it
    import agent.terminal_env_provider  # noqa: F401
except ImportError:  # standalone: a minimal stand-in for the ABC the provider subclasses
    _agent = types.ModuleType("agent")
    _provider = types.ModuleType("agent.terminal_env_provider")

    class TerminalEnvironmentProvider:
        pass

    _provider.TerminalEnvironmentProvider = TerminalEnvironmentProvider
    _agent.terminal_env_provider = _provider
    sys.modules.setdefault("agent", _agent)
    sys.modules["agent.terminal_env_provider"] = _provider

from hermes_wsl_terminal import provider as provider_mod
from hermes_wsl_terminal import wsl


@pytest.fixture
def fake_wsl(monkeypatch):
    """A host with one distro (Ubuntu) and one real user (dev)."""
    monkeypatch.delenv("HERMES_WSL_DISTRO", raising=False)
    monkeypatch.delenv("HERMES_WSL_USER", raising=False)
    monkeypatch.setattr(provider_mod.sys, "platform", "win32")
    monkeypatch.setattr(provider_mod.wsl, "resolve_wsl", lambda: "wsl.exe")
    monkeypatch.setattr(provider_mod.wsl, "list_distros", lambda exe, **kw: ["Ubuntu"])
    monkeypatch.setattr(provider_mod.wsl, "default_distro", lambda exe, **kw: "Ubuntu")
    monkeypatch.setattr(provider_mod.wsl, "user_exists",
                        lambda exe, distro, user, **kw: user == "dev")
    return provider_mod.WslProvider()


def test_check_requirements_accepts_a_case_insensitive_distro_name(fake_wsl, monkeypatch):
    monkeypatch.setenv("HERMES_WSL_DISTRO", "ubuntu")
    assert fake_wsl.check_requirements({}) is True


def test_check_requirements_rejects_an_unknown_distro(fake_wsl, monkeypatch):
    monkeypatch.setenv("HERMES_WSL_DISTRO", "NotARealDistro")
    assert fake_wsl.check_requirements({}) is False


def test_check_requirements_rejects_an_unknown_user(fake_wsl, monkeypatch):
    monkeypatch.setenv("HERMES_WSL_USER", "NoSuchUser")
    assert fake_wsl.check_requirements({}) is False


def test_probe_reports_an_unknown_distro_as_needs_setup(fake_wsl, monkeypatch):
    monkeypatch.setenv("HERMES_WSL_DISTRO", "NotARealDistro")
    status, detail = fake_wsl.probe()
    assert status == "needs_setup"
    assert "NotARealDistro" in detail
    assert "Ubuntu" in detail


def test_probe_reports_an_unknown_user_as_needs_setup(fake_wsl, monkeypatch):
    monkeypatch.setenv("HERMES_WSL_USER", "NoSuchUser")
    status, detail = fake_wsl.probe()
    assert status == "needs_setup"
    assert "NoSuchUser" in detail


def test_create_environment_refuses_an_unknown_distro(fake_wsl, monkeypatch):
    monkeypatch.setenv("HERMES_WSL_DISTRO", "NotARealDistro")
    with pytest.raises(wsl.WslError):
        fake_wsl.create_environment(cwd="~", timeout=30)


def test_create_environment_refuses_an_unknown_user(fake_wsl, monkeypatch):
    monkeypatch.setenv("HERMES_WSL_USER", "NoSuchUser")
    with pytest.raises(wsl.WslError):
        fake_wsl.create_environment(cwd="~", timeout=30)
