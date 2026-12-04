"""Deterministic test environment: English, no update checks, no shell-hook variables, no real keychain."""

import os

import pytest


@pytest.fixture(autouse=True)
def english_ui(monkeypatch):
    monkeypatch.setenv("APARTA_LANG", "en")
    monkeypatch.setenv("APARTA_UPDATES", "off")
    monkeypatch.setenv("APARTA_BRIDGE", "off")
    monkeypatch.setenv("APARTA_BRIDGE_SERVICE", "off")
    monkeypatch.setenv("APARTA_SERVICES", "off")
    for key in list(os.environ):
        if key.startswith(("GIT_CONFIG_", "APARTA_WORKSPACE", "APARTA_PROFILE", "APARTA_PROVIDERS")):
            monkeypatch.delenv(key, raising=False)


@pytest.fixture(autouse=True)
def no_real_keychain(monkeypatch):
    from aparta import keychain

    monkeypatch.setattr(keychain, "_backend", lambda: "")
