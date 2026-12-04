"""Automatic updates arrive within minutes: a launchd agent, or the agents' session hook elsewhere."""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from aparta import service, updates
from aparta.fsutil import SafeWriter


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("APARTA_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "home")
    monkeypatch.delenv("APARTA_SERVICES", raising=False)
    monkeypatch.setenv("APARTA_UPDATES", "auto")
    updates.write_setting("updates", "auto")
    monkeypatch.setattr(updates, "background_capable", lambda: True)
    monkeypatch.setattr(updates.shutil, "which", lambda name: f"/bin/{name}")


@pytest.fixture
def launchd(monkeypatch):
    calls = []
    monkeypatch.setattr(service, "uses_launchd", lambda: True)
    monkeypatch.setattr(service, "launchctl", lambda *a: calls.append(a[0]) or type("R", (), {"returncode": 0, "stderr": ""})())
    return calls


def test_auto_mode_installs_a_ten_minute_agent(launchd):
    updates.ensure_updater(SafeWriter())
    plist = service.agent_path(updates.UPDATER_LABEL).read_text()
    assert "<key>StartInterval</key>\n\t<integer>600</integer>" in plist
    assert "<string>/bin/aparta</string>" in plist and "<string>--background</string>" in plist
    assert "KeepAlive" not in plist
    assert launchd == ["bootout", "bootstrap"]


def test_an_unchanged_agent_is_not_reloaded(launchd):
    updates.ensure_updater(SafeWriter())
    launchd.clear()
    updates.ensure_updater(SafeWriter())
    assert launchd == []


def test_manual_mode_removes_the_agent(launchd, monkeypatch):
    updates.ensure_updater(SafeWriter())
    updates.write_setting("updates", "manual")
    updates.ensure_updater(SafeWriter())
    assert not service.agent_path(updates.UPDATER_LABEL).exists()


def test_development_checkouts_never_get_the_agent(launchd, monkeypatch):
    monkeypatch.setattr(updates, "background_capable", lambda: False)
    updates.ensure_updater(SafeWriter())
    assert not service.agent_path(updates.UPDATER_LABEL).exists()


def test_background_round_updates_and_leaves_a_notice(monkeypatch):
    monkeypatch.setattr(updates, "check_for_update", lambda max_age=0, force=False: "9.9.9")
    monkeypatch.setattr(updates, "run_update", lambda target: True)
    monkeypatch.setattr(updates, "installed_version", lambda: "9.9.9")
    updates.background_update()
    monkeypatch.setattr(updates, "__version__", "9.9.9")
    assert updates.pop_update_notice() == "9.9.9"
    assert updates.pop_update_notice() == ""


def test_background_round_checks_every_ten_minutes(monkeypatch):
    seen = []
    monkeypatch.setattr(updates, "check_for_update", lambda max_age=0, force=False: seen.append(max_age) or "")
    updates.background_update()
    assert seen == [600]


def test_background_round_respects_manual_mode(monkeypatch):
    updates.write_setting("updates", "manual")
    monkeypatch.setattr(updates, "check_for_update", lambda **k: pytest.fail("must not check"))
    updates.background_update()


def test_a_running_round_blocks_another(monkeypatch):
    import os

    updates.write_json("update-lock.json", {"pid": os.getpid(), "at": time.time()})
    monkeypatch.setattr(updates, "check_for_update", lambda **k: pytest.fail("must not check"))
    updates.background_update()


def test_session_hook_starts_a_round_without_launchd_when_stale(monkeypatch):
    spawned = []
    monkeypatch.setattr(service, "uses_launchd", lambda: False)
    monkeypatch.setattr(updates.subprocess, "Popen", lambda args, **k: spawned.append(args))
    updates.kick_background()
    assert spawned == [["/bin/aparta", "update", "--background"]]
    spawned.clear()
    updates.write_json("update-check.json", {"checked_at": time.time(), "latest": ""})
    updates.kick_background()
    assert spawned == []


def test_session_hook_leaves_it_to_launchd(monkeypatch):
    monkeypatch.setattr(service, "uses_launchd", lambda: True)
    monkeypatch.setattr(updates.subprocess, "Popen", lambda *a, **k: pytest.fail("launchd owns it"))
    updates.kick_background()


def test_stale_notice_for_another_version_is_dropped(monkeypatch):
    updates.write_setting(updates.NOTICE_SETTING, "0.0.1")
    assert updates.pop_update_notice() == ""


def test_reapplying_after_an_update_keeps_the_agent(launchd, monkeypatch):
    """The post-update reapply runs with APARTA_UPDATES=off only to silence checks; the agent must survive it."""
    updates.ensure_updater(SafeWriter())
    monkeypatch.setenv("APARTA_UPDATES", "off")
    updates.ensure_updater(SafeWriter())
    assert service.agent_path(updates.UPDATER_LABEL).exists()


def test_background_round_follows_the_saved_mode_not_the_env(monkeypatch):
    seen = []
    monkeypatch.setenv("APARTA_UPDATES", "off")
    monkeypatch.setattr(updates, "check_for_update", lambda max_age=0, force=False: seen.append(1) or "")
    updates.background_update()
    assert seen == [1]
