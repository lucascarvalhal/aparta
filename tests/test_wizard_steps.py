"""Extracted wizard steps, tested with the interactive helpers stubbed."""

from __future__ import annotations

from aparta import prompts, wizard
from aparta.backends import Note
from aparta.discovery import ContextSuggestion
from aparta.profiles import Profile


def _profile() -> Profile:
    return Profile(name="acme", root="~/acme", git_email="a@b.c")


def test_ask_ssh_uses_suggested_key(monkeypatch):
    captured = {}

    def fake_choose(question, options, sentinels=(), default=""):
        captured["default"] = default
        return default

    monkeypatch.setattr(prompts, "choose", fake_choose)
    monkeypatch.setattr(wizard, "list_ssh_keys", lambda: ["/k/a", "/k/b"])
    monkeypatch.setattr(wizard, "_ask_ssh_alias", lambda key, suggested: "github.com-acme")

    s = ContextSuggestion(name="acme", root="~/acme", ssh_key="/k/b")
    profile = _profile()
    generated = wizard._ask_ssh(profile, s, dry_run=False)
    assert captured["default"] == "/k/b"
    assert (profile.ssh_key, profile.ssh_alias, generated) == ("/k/b", "github.com-acme", False)


def test_ask_ssh_generates_new_key(monkeypatch):
    monkeypatch.setattr(prompts, "choose", lambda *a, **kw: wizard.NEW_SSH_KEY)
    monkeypatch.setattr(wizard, "list_ssh_keys", lambda: [])
    monkeypatch.setattr(wizard, "generate_ssh_key", lambda name, dry_run, kind="ed25519": "/new/key")
    monkeypatch.setattr(wizard, "_ask_ssh_alias", lambda key, suggested: "")

    profile = _profile()
    generated = wizard._ask_ssh(profile, None, dry_run=False)
    assert (profile.ssh_key, generated) == ("/new/key", True)


def test_ask_gh_triggers_login_on_sentinel(monkeypatch):
    monkeypatch.setattr(wizard, "list_gh_accounts", lambda: [])
    monkeypatch.setattr(prompts, "choose", lambda *a, **kw: wizard.NEW_GH_LOGIN)
    monkeypatch.setattr(wizard, "login_new_gh_account", lambda name, dry_run: "new-user")
    profile = _profile()
    wizard._ask_gh(profile, None, dry_run=False)
    assert profile.gh_user == "new-user"


def test_ask_gcloud_skip_means_no_project_prompt(monkeypatch):
    monkeypatch.setattr(wizard, "list_gcloud_accounts", lambda: ["a@b.c"])
    monkeypatch.setattr(prompts, "choose", lambda *a, **kw: "")
    profile = _profile()
    wizard._ask_gcloud(profile, None, dry_run=False)
    assert (profile.gcloud_account, profile.gcloud_project, profile.gcloud_isolated) == ("", "", False)


def test_ask_gcloud_offers_isolation_when_an_account_is_chosen(monkeypatch):
    monkeypatch.setattr(wizard, "list_gcloud_accounts", lambda: ["a@b.c"])
    monkeypatch.setattr(prompts, "choose", lambda *a, **kw: "a@b.c")
    class FakeText:
        def __init__(self, *a, **kw):
            pass

        def ask(self):
            return "acme-prod"

    class FakeSelect:
        """The isolation question: pick the first choice (isolated)."""

        def __init__(self, *a, **kw):
            self.choices = kw.get("choices", [])

        def ask(self):
            return self.choices[0].value

    import questionary as q

    monkeypatch.setattr(q, "text", FakeText)
    monkeypatch.setattr(q, "select", FakeSelect)
    profile = _profile()
    wizard._ask_gcloud(profile, None, dry_run=False)
    assert (profile.gcloud_account, profile.gcloud_project, profile.gcloud_isolated) == ("a@b.c", "acme-prod", True)


def test_backends_return_notes_instead_of_printing(tmp_path, monkeypatch):
    from aparta.backends.gh import apply_gh
    from aparta.fsutil import SafeWriter
    from aparta.profiles import Profile

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / ".config"))
    profile = Profile(name="x", root="~/x", git_email="a@b.c", gh_user="u")
    notes = apply_gh(profile, SafeWriter())
    assert len(notes) == 1
    assert isinstance(notes[0], Note)
    assert notes[0].level == "warn"
