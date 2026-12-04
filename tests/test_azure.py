"""Azure backend: isolated az config, Azure DevOps defaults, and the PAT that never leaves the keychain."""

from __future__ import annotations

import io
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from aparta import auth, keychain
from aparta.backends import azure
from aparta.backends.git import render_workspace_gitconfig
from aparta.fsutil import SafeWriter
from aparta.profiles import Profile, load_profiles, save_profiles
from aparta.providers import canonical_provider, validate_provider, workspace_env
from aparta.workspaces import Workspace


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("APARTA_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "home")


@pytest.fixture
def vault(monkeypatch):
    """An in-memory keychain standing in for the OS one."""
    secrets: dict[str, str] = {}
    monkeypatch.setattr(keychain, "store", lambda account, secret: secrets.__setitem__(account, secret))
    monkeypatch.setattr(keychain, "read", lambda account: secrets.get(account, ""))
    monkeypatch.setattr(keychain, "delete", lambda account: secrets.pop(account, None) is not None)
    return secrets


def _profile(**overrides) -> Profile:
    fields = dict(
        name="cruzeiro",
        root="~/projects/cruzeiro",
        git_email="ana@uni.example",
        azure_account="ana@uni.example",
        azdo_org="uni",
        azdo_pat=True,
    )
    fields.update(overrides)
    return Profile(**fields)


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("uni", "uni"),
        ("https://dev.azure.com/uni", "uni"),
        ("https://dev.azure.com/uni/", "uni"),
        ("https://ana@dev.azure.com/uni/proj/_git/repo", "uni"),
        ("dev.azure.com/uni/proj", "uni"),
        ("https://uni.visualstudio.com", "uni"),
        ("", ""),
        ("not an org!", ""),
    ],
)
def test_normalize_org(raw, expected):
    assert azure.normalize_org(raw) == expected


def test_provider_aliases():
    assert canonical_provider("az") == "azure"
    assert canonical_provider("azdo") == "azure-devops"
    assert canonical_provider("ado") == "azure-devops"


def test_env_points_az_at_the_profile_dir_and_never_carries_the_pat(tmp_path):
    env = _profile().env()
    assert env["AZURE_CONFIG_DIR"] == str(tmp_path / "xdg" / "azure-cruzeiro")
    assert env["AZURE_EXTENSION_DIR"] == str(tmp_path / "home" / ".azure" / "cliextensions")
    assert "AZURE_DEVOPS_EXT_PAT" not in env


def test_providers_follow_what_the_profile_has():
    assert {"azure", "azure-devops"} <= set(_profile().providers)
    assert "azure-devops" not in _profile(azdo_pat=False).providers
    assert "azure" not in _profile(azure_account="", azdo_org="", azdo_pat=False).providers
    with pytest.raises(ValueError):
        validate_provider(_profile(azdo_pat=False), "azure-devops")


def test_azure_fields_roundtrip_in_toml(tmp_path):
    path = tmp_path / "profiles.toml"
    save_profiles({"cruzeiro": _profile(azdo_project="Portal", azure_tenant="uni.example")}, SafeWriter(), path)
    loaded = load_profiles(path)["cruzeiro"]
    assert (loaded.azdo_org, loaded.azdo_project, loaded.azure_tenant, loaded.azdo_pat) == (
        "uni",
        "Portal",
        "uni.example",
        True,
    )
    assert "pat =" not in path.read_text().replace("azdo_pat =", "")


def test_workspace_gitconfig_routes_azure_devops_https_to_the_helper():
    profile = _profile()
    workspace = Workspace("portal", "/tmp/portal", "cruzeiro", ["git", "azure-devops"])
    text = render_workspace_gitconfig(profile, workspace)
    assert '[credential "https://dev.azure.com"]' in text
    assert '[credential "https://uni.visualstudio.com"]' in text
    assert "\thelper =\n\thelper = !aparta git-credential cruzeiro" in text


def test_workspace_gitconfig_without_the_provider_has_no_helper():
    profile = _profile()
    workspace = Workspace("portal", "/tmp/portal", "cruzeiro", ["git"])
    assert "credential" not in render_workspace_gitconfig(profile, workspace)
    no_pat = _profile(azdo_pat=False)
    assert "credential" not in render_workspace_gitconfig(no_pat, Workspace("p", "/tmp/p", "cruzeiro", ["git", "azure-devops"]))


def test_workspace_env_with_only_azure_devops_still_binds_the_gitconfig(tmp_path):
    workspace = Workspace("portal", str(tmp_path), "cruzeiro", ["azure-devops"])
    env = workspace_env(workspace, _profile())
    assert env["GIT_CONFIG_VALUE_0"] == str(workspace.gitconfig_path)
    assert "AZURE_DEVOPS_EXT_PAT" not in env


def test_credential_response_only_for_azure_devops_hosts(vault):
    vault[azure.pat_account("cruzeiro")] = "secretpat"
    profile = _profile()
    assert azure.credential_response(profile, {"protocol": "https", "host": "dev.azure.com"}) == {
        "username": "pat",
        "password": "secretpat",
    }
    assert azure.credential_response(profile, {"protocol": "https", "host": "uni.visualstudio.com", "username": "ana"}) == {
        "username": "ana",
        "password": "secretpat",
    }
    assert azure.credential_response(profile, {"protocol": "https", "host": "github.com"}) == {}
    assert azure.credential_response(profile, {"protocol": "http", "host": "dev.azure.com"}) == {}


def test_credential_response_without_a_stored_pat_stays_silent(vault):
    assert azure.credential_response(_profile(), {"protocol": "https", "host": "dev.azure.com"}) == {}


def test_git_credential_command_speaks_the_git_protocol(tmp_path, vault):
    from aparta.cli import app
    from aparta.profiles import profiles_path

    save_profiles({"cruzeiro": _profile()}, SafeWriter(), profiles_path())
    vault[azure.pat_account("cruzeiro")] = "secretpat"
    runner = CliRunner()
    stdin = "protocol=https\nhost=dev.azure.com\npath=uni/proj/_git/repo\n\n"
    result = runner.invoke(app, ["git-credential", "cruzeiro", "get"], input=stdin)
    assert result.exit_code == 0
    assert result.output == "username=pat\npassword=secretpat\n"
    for action in ("store", "erase"):
        assert runner.invoke(app, ["git-credential", "cruzeiro", action], input=stdin).output == ""
    assert vault[azure.pat_account("cruzeiro")] == "secretpat"
    assert runner.invoke(app, ["git-credential", "ghost", "get"], input=stdin).output == ""


def test_apply_creates_the_dir_and_devops_defaults(tmp_path, vault):
    vault[azure.pat_account("cruzeiro")] = "secretpat"
    profile = _profile(azdo_project="Portal")
    notes = azure.apply_azure(profile, SafeWriter())
    config = profile.azure_config_dir / "azuredevops" / "config"
    assert "organization = https://dev.azure.com/uni" in config.read_text()
    assert "project = Portal" in config.read_text()
    assert all(note.level == "info" for note in notes)


def test_apply_keeps_unrelated_extension_defaults():
    rendered = azure.render_devops_defaults("[defaults]\nfoo = bar\nproject = Old\n", "uni", "")
    assert "foo = bar" in rendered
    assert "project" not in rendered
    assert "organization = https://dev.azure.com/uni" in rendered


def test_apply_warns_when_the_pat_is_missing(vault):
    notes = azure.apply_azure(_profile(), SafeWriter())
    assert any(note.level == "warn" and "PAT" in note.text for note in notes)


def test_apply_dry_run_touches_nothing():
    profile = _profile()
    azure.apply_azure(profile, SafeWriter(dry_run=True))
    assert not profile.azure_config_dir.exists()


def test_keychain_store_passes_the_secret_through_stdin(monkeypatch):
    seen = {}

    def run(args, input=None, **kwargs):
        seen["args"], seen["input"] = args, input
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(keychain, "_backend", lambda: "macos")
    monkeypatch.setattr(keychain.subprocess, "run", run)
    keychain.store("azure-devops:cruzeiro", "secretpat")
    assert "secretpat" not in " ".join(seen["args"])
    assert "secretpat" in seen["input"]


def test_keychain_rejects_unsafe_values(monkeypatch):
    monkeypatch.setattr(keychain, "_backend", lambda: "macos")
    with pytest.raises(keychain.KeychainError):
        keychain.store('bad" account', "x")
    with pytest.raises(keychain.KeychainError):
        keychain.store("ok", 'se"cret')


def test_keychain_store_never_falls_back_to_a_file():
    with pytest.raises(keychain.KeychainError):
        keychain.store("azure-devops:cruzeiro", "secretpat")


def _result(code: int, stdout: str = "", stderr: str = ""):
    def run(args, **kwargs):
        return subprocess.CompletedProcess(args, code, stdout=stdout, stderr=stderr)

    return run


def test_check_azure_ok_when_token_and_user_match(monkeypatch):
    monkeypatch.setattr(auth.subprocess, "run", _result(0, stdout='{"accessToken": "x"}'))
    monkeypatch.setattr(azure, "signed_in_user", lambda profile: "ana@uni.example")
    status = auth.check_azure(_profile())
    assert status.state == auth.OK and status.renewable


def test_check_azure_flags_the_wrong_user(monkeypatch):
    monkeypatch.setattr(auth.subprocess, "run", _result(0, stdout='{"accessToken": "x"}'))
    monkeypatch.setattr(azure, "signed_in_user", lambda profile: "other@corp.example")
    assert auth.check_azure(_profile()).state == auth.REAUTH


@pytest.mark.parametrize(
    "stderr, state",
    [
        ("ERROR: Please run 'az login' to setup account.", auth.MISSING),
        ("AADSTS700082: The refresh token has expired. Please run 'az login'", auth.REAUTH),
        ("AADSTS50076: interaction_required", auth.REAUTH),
    ],
)
def test_check_azure_classifies_failures(monkeypatch, stderr, state):
    monkeypatch.setattr(auth.subprocess, "run", _result(1, stderr=stderr))
    assert auth.check_azure(_profile()).state == state


def test_check_azure_probes_inside_the_profile_dir(monkeypatch):
    seen = {}

    def run(args, env=None, **kwargs):
        seen["args"], seen["env"] = args, env
        return subprocess.CompletedProcess(args, 1, "", "Please run 'az login'")

    monkeypatch.setenv("AZURE_CONFIG_DIR", "/someone/else")
    monkeypatch.setattr(auth.subprocess, "run", run)
    profile = _profile()
    auth.check_azure(profile)
    assert seen["env"]["AZURE_CONFIG_DIR"] == str(profile.azure_config_dir)
    assert azure.DEVOPS_RESOURCE in seen["args"]


def test_check_azure_devops_states(monkeypatch, vault):
    profile = _profile()
    assert auth.check_azure_devops(profile).state == auth.MISSING
    vault[azure.pat_account("cruzeiro")] = "secretpat"
    monkeypatch.setattr(azure, "probe_pat", lambda org, pat: ("ok", "Ana"))
    assert auth.check_azure_devops(profile).state == auth.OK
    monkeypatch.setattr(azure, "probe_pat", lambda org, pat: ("invalid", "expired"))
    assert auth.check_azure_devops(profile).state == auth.REAUTH
    monkeypatch.setattr(azure, "probe_pat", lambda org, pat: ("unknown", "offline"))
    assert auth.check_azure_devops(profile).state == auth.UNKNOWN
    assert auth.check_azure_devops(_profile(azdo_pat=False)) is None


class _Response(io.BytesIO):
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_probe_pat_reads_the_authenticated_user(monkeypatch):
    seen = {}

    def urlopen(request, timeout):
        seen["auth"] = request.get_header("Authorization")
        seen["url"] = request.full_url
        return _Response(b'{"authenticatedUser": {"id": "1234", "providerDisplayName": "Ana"}}')

    monkeypatch.setattr(azure.urllib.request, "urlopen", urlopen)
    assert azure.probe_pat("uni", "secretpat") == ("ok", "Ana")
    assert seen["url"] == "https://dev.azure.com/uni/_apis/connectionData"
    assert seen["auth"].startswith("Basic ")


def test_probe_pat_treats_401_and_anonymous_as_invalid(monkeypatch):
    def unauthorized(request, timeout):
        raise azure.urllib.error.HTTPError(request.full_url, 401, "Unauthorized", {}, None)

    monkeypatch.setattr(azure.urllib.request, "urlopen", unauthorized)
    assert azure.probe_pat("uni", "secretpat")[0] == "invalid"
    monkeypatch.setattr(
        azure.urllib.request,
        "urlopen",
        lambda request, timeout: _Response(b'{"authenticatedUser": {"id": "00000000-0000-0000-0000-000000000000"}}'),
    )
    assert azure.probe_pat("uni", "secretpat")[0] == "invalid"


def test_opt_in_export_reads_the_pat(vault):
    from aparta.runner import profile_env

    vault[azure.pat_account("cruzeiro")] = "secretpat"
    assert "AZURE_DEVOPS_EXT_PAT" not in profile_env(_profile())
    assert profile_env(_profile(), with_azure_pat=True)["AZURE_DEVOPS_EXT_PAT"] == "secretpat"


def test_remove_forgets_the_pat_and_the_dir(tmp_path, vault, monkeypatch):
    from aparta import remove

    vault[azure.pat_account("cruzeiro")] = "secretpat"
    profile = _profile(root=str(tmp_path / "projects" / "cruzeiro"))
    profile.azure_config_dir.mkdir(parents=True)
    remove.remove_profile(profile, SafeWriter(), home=tmp_path / "home")
    assert vault == {}
    assert not profile.azure_config_dir.exists()


def test_ssh_key_for_azure_is_rsa(monkeypatch, tmp_path):
    from aparta.backends import ssh

    seen = {}

    def run(args, **kwargs):
        seen["args"] = args
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(ssh.subprocess, "run", run)
    (tmp_path / "home").mkdir()
    key = ssh.key_path("cruzeiro", "rsa")
    assert key.name == "id_rsa_cruzeiro"
    ssh.create_key(key, "c", "rsa")
    assert seen["args"][1:5] == ["-t", "rsa", "-b", "4096"]
