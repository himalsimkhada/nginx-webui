"""Tests for the host control agent: token check, safe restart, startup guard."""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import host_agent as ha  # noqa: E402


def test_token_required_when_configured(monkeypatch):
    monkeypatch.setattr(ha, "AGENT_TOKEN", "s3cret")
    assert ha._authorized({"X-Agent-Token": "s3cret"}) is True
    assert ha._authorized({"X-Agent-Token": "wrong"}) is False
    assert ha._authorized({}) is False


def test_restart_refused_when_nginx_t_fails(monkeypatch):
    calls = []

    def _run(argv, timeout=30):
        calls.append(argv)
        if "-t" in argv:
            return "", "nginx: [emerg] bad", 1
        return "", "", 0
    monkeypatch.setattr(ha, "_run", _run)
    monkeypatch.setattr(ha, "_sudo", lambda argv: argv)  # os.geteuid is POSIX-only
    r = ha._action("restart")
    assert r["ok"] is False and "not restarting" in r["error"]
    assert not any("systemctl" in a for a in calls)


def test_unknown_action():
    assert ha._action("rm -rf /") is None


def test_refuses_non_loopback_bind_without_token(monkeypatch):
    monkeypatch.setattr(ha, "AGENT_TOKEN", "")
    monkeypatch.setattr(sys, "argv", ["host_agent.py", "--bind", "0.0.0.0"])
    with pytest.raises(SystemExit):
        ha.main()
