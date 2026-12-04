"""Token bridge: a local metadata server that lets SDKs and Terraform renew with the gcloud login."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from aparta import auth, bridge
from aparta.fsutil import SafeWriter
from aparta.profiles import Profile


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("APARTA_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "home")
    monkeypatch.delenv("APARTA_BRIDGE", raising=False)


def _profile(**overrides) -> Profile:
    fields = dict(
        name="eneva",
        root="~/eneva",
        git_email="ana@eneva.example",
        gcloud_account="ana@eneva.example",
        gcloud_project="eneva-prod",
        gcloud_isolated=True,
    )
    fields.update(overrides)
    return Profile(**fields)


def _global_adc(tmp_path) -> Path:
    path = tmp_path / "home" / ".config" / "gcloud" / "application_default_credentials.json"
    path.parent.mkdir(parents=True)
    path.write_text("{}")
    return path


def test_bridge_replaces_the_adc_file_in_the_env():
    env = _profile().env()
    assert env["GCE_METADATA_HOST"] == env["GCE_METADATA_IP"] == _profile().bridge_address
    assert "GOOGLE_APPLICATION_CREDENTIALS" not in env


def test_a_global_adc_keeps_the_file_mode(tmp_path):
    _global_adc(tmp_path)
    profile = _profile()
    assert profile.wants_bridge and not profile.bridge_active
    assert "GOOGLE_APPLICATION_CREDENTIALS" in profile.env()
    assert "GCE_METADATA_HOST" not in profile.env()


@pytest.mark.parametrize(
    "overrides",
    [{"gcloud_bridge": False}, {"gcloud_isolated": False}, {"gcloud_account": ""}],
)
def test_bridge_needs_isolated_gcloud_with_an_account_and_the_switch_on(overrides):
    profile = _profile(**overrides)
    assert not profile.wants_bridge
    assert "GCE_METADATA_HOST" not in profile.env()


def test_kill_switch_turns_the_bridge_off(monkeypatch):
    monkeypatch.setenv("APARTA_BRIDGE", "off")
    assert not _profile().wants_bridge


def test_ports_are_stable_distinct_and_overridable():
    assert _profile().bridge_port == _profile().bridge_port
    assert 41000 <= _profile().bridge_port < 49000
    assert _profile(name="other").bridge_port != _profile().bridge_port
    assert _profile(gcloud_bridge_port=47001).bridge_port == 47001


class _Source:
    def __init__(self, profile: Profile, token: str = "tok", error: str = "") -> None:
        self._profile, self.token, self.error = profile, token, error

    def profile(self):
        return self._profile

    def get(self):
        return ("", 0.0, self.error) if self.error else (self.token, time.time() + 1800, "")


@pytest.fixture
def served():
    started = []

    def start(source) -> int:
        server = bridge.BridgeServer(0, source)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        started.append(server)
        return server.server_address[1]

    yield start
    for server in started:
        server.shutdown()


def _get(port: int, path: str, headers: dict | None = None):
    request = urllib.request.Request(f"http://127.0.0.1:{port}{path}", headers={"Metadata-Flavor": "Google"} if headers is None else headers)
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, response.headers.get("Metadata-Flavor"), response.read().decode()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.headers.get("Metadata-Flavor"), exc.read().decode()


TOKEN = "/computeMetadata/v1/instance/service-accounts/default/token"


def test_token_endpoint_answers_like_the_metadata_server(served):
    port = served(_Source(_profile()))
    status, flavor, body = _get(port, TOKEN + "?scopes=x")
    data = json.loads(body)
    assert (status, flavor, data["access_token"], data["token_type"]) == (200, "Google", "tok", "Bearer")
    assert 0 < data["expires_in"] <= 1800


def test_requests_without_the_flavor_header_are_refused(served):
    port = served(_Source(_profile()))
    assert _get(port, TOKEN, headers={})[0] == 403


def test_requests_for_another_host_are_refused(served):
    port = served(_Source(_profile()))
    assert _get(port, TOKEN, headers={"Metadata-Flavor": "Google", "Host": f"evil.example:{port}"})[0] == 403
    assert _get(port, TOKEN, headers={"Metadata-Flavor": "Google", "X-Forwarded-For": "1.2.3.4"})[0] == 403


def test_discovery_endpoints(served):
    port = served(_Source(_profile()))
    assert _get(port, "/")[:2] == (200, "Google")
    info = json.loads(_get(port, "/computeMetadata/v1/instance/service-accounts/default/?recursive=true")[2])
    assert info["email"] == "ana@eneva.example"
    assert _get(port, "/computeMetadata/v1/instance/service-accounts/ana@eneva.example/token")[0] == 200
    assert _get(port, "/computeMetadata/v1/instance/service-accounts/default/email")[2] == "ana@eneva.example"
    assert _get(port, "/computeMetadata/v1/project/project-id")[2] == "eneva-prod"
    assert _get(port, "/computeMetadata/v1/instance/zone")[0] == 404


def test_expired_credential_answers_503_with_the_fix(served):
    port = served(_Source(_profile(), error="aparta: the gcloud credential of profile 'eneva' needs `aparta login eneva`"))
    status, _flavor, body = _get(port, TOKEN)
    assert status == 503 and "aparta login eneva" in body


def test_token_source_caches_until_close_to_expiry(monkeypatch):
    calls = []
    monkeypatch.setattr(bridge, "load_profiles", lambda: {"eneva": _profile()})
    monkeypatch.setattr(bridge, "mint", lambda p: calls.append(1) or ("tok", time.time() + 3600, ""))
    source = bridge.TokenSource("eneva")
    assert source.get()[0] == source.get()[0] == "tok"
    assert len(calls) == 1


def test_token_source_backs_off_after_a_failure(monkeypatch):
    calls = []
    monkeypatch.setattr(bridge, "load_profiles", lambda: {"eneva": _profile()})
    monkeypatch.setattr(bridge, "mint", lambda p: calls.append(1) or ("", 0.0, "needs login"))
    source = bridge.TokenSource("eneva")
    assert source.get()[2] == source.get()[2] == "needs login"
    assert len(calls) == 1


def test_mint_runs_gcloud_in_the_profile_scope_without_prompts(monkeypatch):
    seen = {}

    def run(args, env=None, **kwargs):
        seen.update(args=args, env=env, stdin=kwargs.get("stdin"))
        return subprocess.CompletedProcess(args, 0, "tok\n", "")

    monkeypatch.setenv("GCE_METADATA_HOST", "127.0.0.1:1")
    monkeypatch.setattr(bridge.subprocess, "run", run)
    profile = _profile()
    token, expiry, error = bridge.mint(profile)
    assert (token, error) == ("tok", "")
    assert expiry > time.time()
    assert seen["args"][-1] == "ana@eneva.example"
    assert seen["env"]["CLOUDSDK_CONFIG"] == str(profile.gcloud_config_dir)
    assert seen["env"]["CLOUDSDK_CORE_DISABLE_PROMPTS"] == "1"
    assert "GCE_METADATA_HOST" not in seen["env"]
    assert seen["stdin"] == subprocess.DEVNULL


def test_mint_failure_points_to_login(monkeypatch):
    monkeypatch.setattr(bridge.subprocess, "run", lambda args, **k: subprocess.CompletedProcess(args, 1, "", "Reauthentication failed"))
    assert "aparta login eneva" in bridge.mint(_profile())[2]


def test_token_expiry_reads_gclouds_cache():
    profile = _profile()
    profile.gcloud_config_dir.mkdir(parents=True)
    with sqlite3.connect(profile.gcloud_config_dir / "access_tokens.db") as conn:
        conn.execute("create table access_tokens (account_id text primary key, token_expiry timestamp)")
        conn.execute("insert into access_tokens values (?, ?)", ("ana@eneva.example", "2030-01-01 00:00:00.000000"))
    assert bridge.token_expiry(profile) == pytest.approx(1893456000)


def test_check_adc_probes_through_the_bridge(monkeypatch):
    for outcome, state in (("ok", auth.OK), ("reauth", auth.REAUTH), ("down", auth.UNKNOWN)):
        monkeypatch.setattr(bridge, "probe", lambda p, o=outcome: (o, "detail"))
        assert auth.check_adc(_profile()).state == state


def test_a_bridge_workspace_does_not_need_the_adc_file():
    assert auth.missing_adc(_profile(), {"adc"}) is None
    assert auth.missing_adc(_profile(gcloud_bridge=False), {"adc"}) is not None


def test_login_adc_step_uses_the_bridge_without_a_browser(monkeypatch):
    monkeypatch.setattr(bridge, "ensure_running", lambda writer: [])
    monkeypatch.setattr(bridge, "start_on_demand", lambda: None)
    monkeypatch.setattr(bridge, "probe", lambda p: ("ok", ""))
    monkeypatch.setattr(auth, "_ensure_adc", lambda *a, **k: pytest.fail("the ADC file flow must not run"))
    assert auth._adc_step(_profile(), auth.Console(), False) is True


def test_login_without_a_terminal_keeps_the_file_flow_when_a_global_adc_exists(tmp_path, monkeypatch):
    _global_adc(tmp_path)
    monkeypatch.setattr(auth.sys.stdin, "isatty", lambda: False, raising=False)
    used = []
    monkeypatch.setattr(auth, "_ensure_adc", lambda *a, **k: used.append(1) or True)
    assert auth._adc_step(_profile(), auth.Console(), False) is True
    assert used == [1]


def test_parking_the_global_adc_activates_the_bridge(tmp_path, monkeypatch):
    adc = _global_adc(tmp_path)
    monkeypatch.setattr(auth.sys.stdin, "isatty", lambda: True, raising=False)
    monkeypatch.setattr(auth.prompts, "confirm", lambda *a, **k: True)
    monkeypatch.setattr(auth, "_reapply_bridge_profiles", lambda: None)
    assert auth.offer_park_global_adc(auth.Console()) is True
    assert not adc.exists()
    assert adc.with_name(adc.name + ".aparta-fallback").exists()
    assert _profile().bridge_active


def test_apply_moves_the_profile_adc_aside_when_the_bridge_is_active(tmp_path, monkeypatch):
    from aparta import apply

    profile = _profile(root=str(tmp_path / "eneva"))
    profile.adc_path.parent.mkdir(parents=True)
    profile.adc_path.write_text("{}")
    monkeypatch.setattr(apply, "BACKENDS", [])
    monkeypatch.setattr(apply, "install_for_current_shell", lambda writer: False)
    apply.apply_profile(profile, SafeWriter(), siblings={"eneva": profile})
    assert not profile.adc_path.exists()
    assert list(profile.adc_path.parent.glob("application_default_credentials.json.bak-aparta-*"))


def test_service_is_left_alone_when_disabled(monkeypatch):
    monkeypatch.setenv("APARTA_BRIDGE_SERVICE", "off")
    monkeypatch.setattr(bridge, "_launchctl", lambda *a: pytest.fail("launchctl must not run"))
    assert bridge.ensure_running(SafeWriter()) == []


def test_plist_runs_this_interpreter_and_keeps_alive():
    plist = bridge.render_plist()
    assert "<string>-m</string>" in plist and "<string>serve</string>" in plist
    assert "<key>KeepAlive</key>" in plist and bridge.LABEL in plist


def test_runtime_failures_are_not_reported_as_reauth(served):
    port = served(_Source(_profile(), error="aparta: gcloud failed for profile 'eneva': no such file"))
    status, _flavor, body = _get(port, TOKEN)
    assert status == 500 and "gcloud failed" in body


def test_mint_finds_gcloud_outside_a_bare_path(monkeypatch, tmp_path):
    fake = tmp_path / "home" / "google-cloud-sdk" / "bin" / "gcloud"
    fake.parent.mkdir(parents=True)
    fake.write_text("")
    monkeypatch.setattr(bridge.shutil, "which", lambda name: None)
    monkeypatch.setattr(bridge.Path, "exists", lambda self: str(self) == str(fake))
    assert bridge.gcloud_executable() == str(fake)


def test_plist_carries_the_installing_path(monkeypatch):
    monkeypatch.setenv("PATH", "/opt/homebrew/bin:/usr/bin")
    assert "<key>PATH</key>\n\t\t<string>/opt/homebrew/bin:/usr/bin</string>" in bridge.render_plist()


def test_a_changed_plist_restarts_a_running_service(monkeypatch):
    monkeypatch.delenv("APARTA_BRIDGE_SERVICE", raising=False)
    monkeypatch.delenv("APARTA_SERVICES", raising=False)
    monkeypatch.setattr(bridge, "load_profiles", lambda: {"eneva": _profile()})
    monkeypatch.setattr(bridge, "_uses_launchd", lambda: True)
    monkeypatch.setattr(bridge, "running_state", lambda: {"pid": 1, "version": bridge.__version__})
    calls = []
    monkeypatch.setattr(bridge, "_launchctl", lambda *a: calls.append(a[0]) or subprocess.CompletedProcess(a, 0, "", ""))
    bridge.ensure_running(SafeWriter())
    assert calls == ["bootout", "bootstrap"]
    calls.clear()
    bridge.ensure_running(SafeWriter())
    assert calls == []
