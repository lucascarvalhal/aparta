"""Logins that stay in the terminal: password reauth, pasted tokens, device code, and switching accounts."""

from __future__ import annotations

import subprocess

import pytest

from aparta import auth, prompts
from aparta.backends import azure
from aparta.profiles import Profile


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("APARTA_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setattr(prompts, "flush_stdin", lambda: None)


@pytest.fixture
def tty(monkeypatch):
    monkeypatch.setattr(auth.sys.stdin, "isatty", lambda: True, raising=False)


@pytest.fixture
def calls(monkeypatch):
    """Record every subprocess.run; `responses` maps a command prefix to its exit code and stdout."""
    seen: list[dict] = []
    responses: dict[tuple[str, ...], tuple[int, str]] = {}

    def run(args, **kwargs):
        seen.append({"args": args, **kwargs})
        for prefix, (code, out) in responses.items():
            if tuple(args[: len(prefix)]) == prefix:
                return subprocess.CompletedProcess(args, code, out, "")
        return subprocess.CompletedProcess(args, 0, "", "")

    class Popen:
        def __init__(self, args, **kwargs):
            seen.append({"args": args, **kwargs})
            self.returncode, err = 0, ""
            for prefix, (code, out) in responses.items():
                if tuple(args[: len(prefix)]) == prefix:
                    self.returncode, err = code, out
            self.stderr = iter(err.splitlines(keepends=True))

        def wait(self):
            return self.returncode

    monkeypatch.setattr(auth.subprocess, "run", run)
    monkeypatch.setattr(auth.subprocess, "Popen", Popen)
    monkeypatch.setattr(azure.subprocess, "run", run)
    return seen, responses


def _gcloud_profile() -> Profile:
    return Profile(name="eneva", root="~/eneva", git_email="a@b.c", gcloud_account="ana@eneva.example", gcloud_isolated=True)


def _commands(seen) -> list[list[str]]:
    return [call["args"][:4] for call in seen]


def test_gcloud_reauth_asks_the_password_in_the_terminal_and_never_opens_the_browser(tty, calls, monkeypatch):
    seen, _responses = calls
    monkeypatch.setattr(auth, "check_gcloud", lambda p: auth.AuthStatus("gcloud", auth.OK))
    assert auth._gcloud_login(_gcloud_profile(), auth.Console(), False) is True
    reauth = seen[0]
    assert reauth["args"][:3] == ["gcloud", "auth", "print-access-token"]
    assert reauth["stdout"] == subprocess.DEVNULL
    assert reauth["stderr"] == subprocess.PIPE
    assert "stdin" not in reauth
    assert "CLOUDSDK_CORE_DISABLE_PROMPTS" not in reauth["env"]
    assert ["gcloud", "auth", "login", "ana@eneva.example"] not in _commands(seen)


def test_gcloud_falls_back_to_the_browser_when_the_password_is_not_enough(tty, calls, monkeypatch):
    seen, responses = calls
    responses[("gcloud", "auth", "print-access-token")] = (1, "")
    assert auth._gcloud_login(_gcloud_profile(), auth.Console(), False) is True
    assert ["gcloud", "auth", "login", "ana@eneva.example"] in _commands(seen)


def test_gcloud_without_a_terminal_skips_the_password_prompt(calls, monkeypatch):
    seen, _responses = calls
    monkeypatch.setattr(auth.sys.stdin, "isatty", lambda: False, raising=False)
    auth._gcloud_login(_gcloud_profile(), auth.Console(), False)
    assert _commands(seen)[0] == ["gcloud", "auth", "login", "ana@eneva.example"]


def _gh_profile() -> Profile:
    return Profile(name="acme", root="~/acme", git_email="a@b.c", gh_user="ana-acme")


def test_gh_token_login_stays_in_the_terminal(tty, calls, monkeypatch):
    seen, responses = calls
    responses[("gh", "api", "user")] = (0, "ana-acme\n")
    monkeypatch.setattr(prompts, "select", lambda *a, **k: "token")
    monkeypatch.setattr(prompts, "secret", lambda q: "ghp_token")
    assert auth._gh_login(_gh_profile(), auth.Console(), False) is True
    login = next(call for call in seen if call["args"][:3] == ["gh", "auth", "login"])
    assert "--with-token" in login["args"]
    assert login["input"] == "ghp_token"
    assert "ghp_token" not in " ".join(login["args"])
    assert login["env"]["GH_CONFIG_DIR"].endswith("gh-acme")


def test_gh_token_of_another_user_is_refused(tty, calls, monkeypatch):
    _seen, responses = calls
    responses[("gh", "api", "user")] = (0, "someone-else\n")
    monkeypatch.setattr(prompts, "select", lambda *a, **k: "token")
    monkeypatch.setattr(prompts, "secret", lambda q: "ghp_token")
    assert auth._gh_login(_gh_profile(), auth.Console(), False) is False


def _az_profile() -> Profile:
    return Profile(name="uni", root="~/uni", git_email="a@b.c", azure_account="ana@uni.example")


def test_azure_login_uses_the_device_code(tty, calls, monkeypatch):
    seen, responses = calls
    responses[("az", "account", "show")] = (0, "ana@uni.example\n")
    assert auth._azure_login(_az_profile(), auth.Console()) is True
    login = next(call for call in seen if call["args"][:2] == ["az", "login"])
    assert "--use-device-code" in login["args"]


def test_azure_offers_the_browser_when_device_code_is_blocked(tty, calls, monkeypatch):
    seen, responses = calls
    attempts = []

    def login(profile, device_code=True):
        attempts.append(device_code)
        return ("", "blocked") if device_code else ("ana@uni.example", "")

    monkeypatch.setattr(azure, "login_azure", login)
    monkeypatch.setattr(prompts, "confirm", lambda *a, **k: True)
    assert auth.azure_sign_in(_az_profile(), auth.Console()) == ("ana@uni.example", "")
    assert attempts == [True, False]


@pytest.fixture
def persisted(monkeypatch):
    saved: list[Profile] = []
    monkeypatch.setattr(auth, "_persist", lambda profile: saved.append(profile))
    monkeypatch.setattr(auth, "cached_check", lambda profile, force=False: [])
    return saved


def test_switch_gcloud_logs_in_the_new_account_and_revokes_the_old(tty, calls, persisted, monkeypatch):
    seen, _responses = calls
    adc = []
    monkeypatch.setattr(prompts, "text", lambda *a, **k: "bia@eneva.example")
    monkeypatch.setattr(auth, "_run_adc_login", lambda profile, env, console, created: adc.append(profile.gcloud_account) or True)
    assert auth.switch_account(_gcloud_profile(), "gcloud") is True
    commands = _commands(seen)
    assert ["gcloud", "auth", "login", "bia@eneva.example"] in commands
    assert ["gcloud", "auth", "revoke", "ana@eneva.example"] in commands
    assert persisted[0].gcloud_account == "bia@eneva.example"
    assert adc == ["bia@eneva.example"]


def test_switch_github_with_a_token_logs_out_the_old_user(tty, calls, persisted, monkeypatch):
    seen, responses = calls
    responses[("gh", "api", "user")] = (0, "ana-new\n")
    monkeypatch.setattr(prompts, "select", lambda *a, **k: "token")
    monkeypatch.setattr(prompts, "secret", lambda q: "ghp_token")
    assert auth.switch_account(_gh_profile(), "gh") is True
    logout = next(call for call in seen if call["args"][:3] == ["gh", "auth", "logout"])
    assert logout["args"][-1] == "ana-acme"
    assert persisted[0].gh_user == "ana-new"


def test_switch_picks_the_only_configured_provider(tty, calls, persisted, monkeypatch):
    switched = []
    monkeypatch.setitem(auth._SWITCHERS, "azure", lambda profile, console: switched.append(profile.name) or True)
    assert auth.switch_account(_az_profile()) is True
    assert switched == ["uni"]


def test_switch_refuses_a_provider_the_profile_does_not_use(persisted):
    assert auth.switch_account(_az_profile(), "gh") is False
    assert persisted == []


def test_switch_adc_means_the_gcloud_account(tty, calls, persisted, monkeypatch):
    switched = []
    monkeypatch.setitem(auth._SWITCHERS, "gcloud", lambda profile, console: switched.append("gcloud") or True)
    assert auth.switch_account(_gcloud_profile(), "adc") is True
    assert switched == ["gcloud"]


def test_cli_switch_flag_routes_to_switch_account(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from aparta.cli import app
    from aparta.fsutil import SafeWriter
    from aparta.profiles import save_profiles, profiles_path

    save_profiles({"uni": _az_profile()}, SafeWriter(), profiles_path())
    routed = []
    monkeypatch.setattr(auth, "switch_account", lambda profile, provider="": routed.append((profile.name, provider)) or True)
    result = CliRunner().invoke(app, ["login", "uni", "--switch", "--provider", "az"])
    assert result.exit_code == 0, result.output
    assert routed == [("uni", "azure")]


SAML_ERROR = (
    "Reauthentication required.\n"
    "ERROR: (gcloud.auth.print-access-token) Please run:\n\n  $ gcloud auth login\n\nto complete reauthentication.\n"
)


def test_sso_reauth_is_remembered_and_its_hint_hidden(tty, calls, monkeypatch, capsys):
    from aparta.fsutil import SafeWriter
    from aparta.profiles import load_profiles, save_profiles

    seen, responses = calls
    responses[("gcloud", "auth", "print-access-token")] = (1, SAML_ERROR)
    profile = _gcloud_profile()
    save_profiles({"eneva": profile}, SafeWriter())
    assert auth._gcloud_login(profile, auth.Console(), False) is True
    assert ["gcloud", "auth", "login", "ana@eneva.example"] in _commands(seen)
    err = capsys.readouterr().err
    assert "Reauthentication required." in err
    assert "gcloud auth login" not in err
    assert load_profiles()["eneva"].gcloud_web_reauth is True


def test_a_remembered_sso_profile_goes_straight_to_the_browser(tty, calls):
    seen, _responses = calls
    profile = _gcloud_profile()
    profile.gcloud_web_reauth = True
    assert auth._gcloud_login(profile, auth.Console(), False) is True
    assert _commands(seen)[0] == ["gcloud", "auth", "login", "ana@eneva.example"]


def test_a_wrong_password_is_not_mistaken_for_sso(tty, calls):
    _seen, responses = calls
    responses[("gcloud", "auth", "print-access-token")] = (1, "Reauthentication failed. Incorrect password.\n")
    profile = _gcloud_profile()
    auth._gcloud_login(profile, auth.Console(), False)
    assert profile.gcloud_web_reauth is False


REVOKED_ERROR = (
    "ERROR: (gcloud.auth.print-access-token) There was a problem refreshing your current auth tokens: "
    "('invalid_grant: Token has been expired or revoked.', {'error': 'invalid_grant'})\n"
    "Please run:\n\n  $ gcloud auth login\n\nto obtain new credentials.\n\n"
    "If you have already logged in with a different account, run:\n\n  $ gcloud config set account ACCOUNT\n\n"
    "to select an already authenticated account to use.\n"
)


def test_an_ended_session_is_explained_once_and_gclouds_block_hidden(tty, calls, capsys):
    seen, responses = calls
    responses[("gcloud", "auth", "print-access-token")] = (1, REVOKED_ERROR)
    profile = _gcloud_profile()
    assert auth._gcloud_login(profile, auth.Console(), False) is True
    captured = capsys.readouterr()
    assert "config set account" not in captured.err
    assert "to obtain new credentials" not in captured.err
    assert "ended for good" in captured.out
    assert "invalid_grant" in captured.out
    assert profile.gcloud_web_reauth is False
    assert ["gcloud", "auth", "login", "ana@eneva.example"] in _commands(seen)
