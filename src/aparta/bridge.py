"""Token bridge: a local stand-in for the GCE metadata server, one port per profile, fed by the profile's gcloud."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from xml.sax.saxutils import escape
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from . import __version__
from .backends import Note
from .config import bridge_enabled, config_dir, read_json, write_json
from .fsutil import SafeWriter
from .i18n import _
from .profiles import Profile, clean_environment, load_profiles

LABEL = "dev.aparta.bridge"
STATE_FILE = "bridge-state.json"
RELOAD_SECONDS = 15
REFRESH_MARGIN = 300
FAILURE_BACKOFF = 10
MINT_TIMEOUT = 60
PROBE_TIMEOUT = 5
SCOPES = [
    "https://www.googleapis.com/auth/cloud-platform",
    "https://www.googleapis.com/auth/userinfo.email",
]


class TokenSource:
    """Access tokens for one profile, minted by its gcloud and cached until close to expiry."""

    def __init__(self, profile_name: str) -> None:
        self.profile_name = profile_name
        self._lock = threading.Lock()
        self._token = ""
        self._expiry = 0.0
        self._error = ""
        self._failed_at = 0.0

    def profile(self) -> Profile | None:
        return load_profiles().get(self.profile_name)

    def get(self) -> tuple[str, float, str]:
        """(token, expiry timestamp, error); an error means no token."""
        with self._lock:
            now = time.time()
            if self._token and self._expiry - now > REFRESH_MARGIN:
                return self._token, self._expiry, ""
            if self._error and now - self._failed_at < FAILURE_BACKOFF:
                return "", 0.0, self._error
            profile = self.profile()
            if profile is None:
                return "", 0.0, f"aparta: profile '{self.profile_name}' no longer exists"
            token, expiry, error = mint(profile)
            if error:
                self._error, self._failed_at = error, now
                return "", 0.0, error
            self._token, self._expiry, self._error = token, expiry, ""
            return token, expiry, ""


def _gcloud_env(profile: Profile) -> dict[str, str]:
    return clean_environment(os.environ, {**profile.gcloud_env(), "CLOUDSDK_CORE_DISABLE_PROMPTS": "1"})


LOGIN_NEEDED = "needs `aparta login"


def gcloud_executable() -> str:
    """gcloud from PATH, or from the usual install places when a service starts with a bare PATH."""
    found = shutil.which("gcloud")
    if found:
        return found
    for candidate in (
        "/opt/homebrew/bin/gcloud",
        "/usr/local/bin/gcloud",
        str(Path.home() / "google-cloud-sdk" / "bin" / "gcloud"),
        "/usr/bin/gcloud",
        "/snap/bin/gcloud",
    ):
        if Path(candidate).exists():
            return candidate
    return "gcloud"


def mint(profile: Profile) -> tuple[str, float, str]:
    """Ask the profile's gcloud for an access token: gcloud refreshes it with the reauth proof it keeps on disk."""
    try:
        r = subprocess.run(
            [gcloud_executable(), "auth", "print-access-token", "--account", profile.gcloud_account],
            env=_gcloud_env(profile),
            capture_output=True,
            text=True,
            timeout=MINT_TIMEOUT,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return "", 0.0, f"aparta: gcloud failed for profile '{profile.name}': {exc}"
    token = r.stdout.strip()
    if r.returncode != 0 or not token:
        return "", 0.0, (
            f"aparta: the gcloud credential of profile '{profile.name}' {LOGIN_NEEDED} {profile.name}`"
        )
    return token, token_expiry(profile) or time.time() + REFRESH_MARGIN * 2, ""


def token_expiry(profile: Profile) -> float | None:
    """When gcloud's cached access token expires, from its access_tokens.db."""
    db = profile.gcloud_config_dir / "access_tokens.db"
    if not db.exists():
        return None
    try:
        with sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=2) as conn:
            row = conn.execute(
                "select token_expiry from access_tokens where account_id = ?", (profile.gcloud_account,)
            ).fetchone()
    except sqlite3.Error:
        return None
    if not row or not row[0]:
        return None
    try:
        return datetime.fromisoformat(str(row[0])).replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        return None


class MetadataHandler(BaseHTTPRequestHandler):
    """The subset of the metadata server that Google auth libraries use to fetch a token."""

    server: "BridgeServer"
    protocol_version = "HTTP/1.1"

    def log_message(self, format, *args) -> None:
        return

    def _send(self, status: int, body: str, content_type: str = "application/text") -> None:
        data = body.encode()
        self.send_response(status)
        self.send_header("Metadata-Flavor", "Google")
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _allowed(self) -> bool:
        port = self.server.server_address[1]
        host = self.headers.get("Host", "")
        return (
            self.headers.get("Metadata-Flavor", "").lower() == "google"
            and "X-Forwarded-For" not in self.headers
            and host in {f"127.0.0.1:{port}", f"localhost:{port}"}
        )

    def do_GET(self) -> None:
        if not self._allowed():
            self._send(403, "Missing Metadata-Flavor:Google header.")
            return
        path = urlsplit(self.path).path.rstrip("/")
        prefix = "/computeMetadata/v1"
        if path in ("", prefix, f"{prefix}/instance"):
            self._send(200, "")
            return
        source = self.server.source
        profile = source.profile()
        if profile is None:
            self._send(404, "not found")
            return
        account = profile.gcloud_account
        accounts = f"{prefix}/instance/service-accounts"
        if path == accounts:
            self._send(200, f"default/\n{account}/\n")
            return
        for alias in ("default", account):
            base = f"{accounts}/{alias}"
            if path == base:
                body = {"aliases": ["default"], "email": account, "scopes": SCOPES}
                self._send(200, json.dumps(body), "application/json")
                return
            if path == f"{base}/email":
                self._send(200, account)
                return
            if path == f"{base}/scopes":
                self._send(200, "\n".join(SCOPES) + "\n")
                return
            if path == f"{base}/token":
                self._token(source)
                return
        if path == f"{prefix}/project/project-id" and profile.gcloud_project:
            self._send(200, profile.gcloud_project)
            return
        self._send(404, "not found")

    def _token(self, source: TokenSource) -> None:
        token, expiry, error = source.get()
        if error:
            self._send(503 if LOGIN_NEEDED in error else 500, error)
            return
        body = {"access_token": token, "expires_in": max(1, int(expiry - time.time())), "token_type": "Bearer"}
        self._send(200, json.dumps(body), "application/json")


class BridgeServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, port: int, source: TokenSource) -> None:
        self.source = source
        super().__init__(("127.0.0.1", port), MetadataHandler)


def wanted_ports() -> dict[str, int]:
    return {name: p.bridge_port for name, p in load_profiles().items() if p.wants_bridge}


def serve() -> None:
    """Keep one listener per profile that wants the bridge, following profile changes."""
    servers: dict[str, BridgeServer] = {}
    errors: dict[str, str] = {}
    while True:
        try:
            wanted = wanted_ports()
        except Exception as exc:
            wanted = {name: server.server_address[1] for name, server in servers.items()}
            errors["profiles"] = str(exc)
        for name in list(servers):
            if wanted.get(name) != servers[name].server_address[1]:
                servers.pop(name).shutdown()
        for name, port in wanted.items():
            if name in servers:
                continue
            try:
                server = BridgeServer(port, TokenSource(name))
            except OSError as exc:
                errors[name] = f"port {port}: {exc}"
                continue
            errors.pop(name, None)
            servers[name] = server
            threading.Thread(target=server.serve_forever, daemon=True).start()
        write_json(
            STATE_FILE,
            {
                "pid": os.getpid(),
                "version": __version__,
                "ports": {name: s.server_address[1] for name, s in servers.items()},
                "errors": errors,
                "updated_at": time.time(),
            },
        )
        time.sleep(RELOAD_SECONDS)


def service_managed() -> bool:
    """APARTA_BRIDGE_SERVICE=off leaves the background service alone, which the tests rely on."""
    return bridge_enabled() and os.environ.get("APARTA_BRIDGE_SERVICE", "").lower() != "off"


def serve_command() -> list[str]:
    return [sys.executable, "-m", "aparta", "bridge", "serve"]


def plist_path() -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"


def log_path() -> Path:
    return config_dir() / "bridge.log"


def service_path() -> str:
    """The PATH the service runs with: the installing shell's, so gcloud resolves as it does for you."""
    return os.environ.get("PATH") or "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"


def render_plist() -> str:
    args = "\n".join(f"\t\t<string>{escape(arg)}</string>" for arg in serve_command())
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
\t<key>Label</key>
\t<string>{LABEL}</string>
\t<key>ProgramArguments</key>
\t<array>
{args}
\t</array>
\t<key>EnvironmentVariables</key>
\t<dict>
\t\t<key>PATH</key>
\t\t<string>{escape(service_path())}</string>
\t</dict>
\t<key>RunAtLoad</key>
\t<true/>
\t<key>KeepAlive</key>
\t<true/>
\t<key>StandardErrorPath</key>
\t<string>{log_path()}</string>
\t<key>StandardOutPath</key>
\t<string>{log_path()}</string>
</dict>
</plist>
"""


def _uses_launchd() -> bool:
    return sys.platform == "darwin" and shutil.which("launchctl") is not None


def _launchctl(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["launchctl", *args], capture_output=True, text=True, timeout=30)


def read_state() -> dict:
    return read_json(STATE_FILE)


def _pid_alive(pid: object) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def running_state() -> dict | None:
    state = read_state()
    return state if _pid_alive(state.get("pid")) else None


def ensure_running(writer: SafeWriter) -> list[Note]:
    """Start or restart the bridge service when some profile wants it; stop it when none does."""
    if not service_managed():
        return []
    if not any(p.wants_bridge for p in load_profiles().values()):
        return stop(writer)
    if writer.dry_run:
        return [Note("info", _("[yellow]--dry-run[/yellow] would start the token bridge"))]
    state = running_state()
    if _uses_launchd():
        changed = writer.write_text(plist_path(), render_plist())
        if state and state.get("version") == __version__ and not changed:
            return []
        domain = f"gui/{os.getuid()}"
        _launchctl("bootout", f"{domain}/{LABEL}")
        r = _launchctl("bootstrap", domain, str(plist_path()))
        if r.returncode != 0:
            return [Note("warn", _("[yellow]warning:[/yellow] the token bridge did not start: {error}", error=r.stderr.strip()))]
    else:
        if state and state.get("version") == __version__:
            return []
        if state:
            _terminate(state)
        _spawn()
    return [Note("info", _("[green]bridge:[/green] token bridge running"))]


def _spawn() -> None:
    log_path().parent.mkdir(parents=True, exist_ok=True)
    with open(log_path(), "a") as log:
        subprocess.Popen(
            serve_command(), stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True
        )


def _terminate(state: dict) -> None:
    try:
        os.kill(int(state["pid"]), 15)
    except (OSError, KeyError, ValueError, TypeError):
        pass


def start_on_demand() -> None:
    """Without launchd, the agents' session hook starts the bridge when it is down."""
    if not service_managed() or _uses_launchd() or running_state():
        return
    if any(p.wants_bridge for p in load_profiles().values()):
        _spawn()


def stop(writer: SafeWriter) -> list[Note]:
    if not service_managed() or writer.dry_run:
        return []
    stopped = False
    if _uses_launchd() and plist_path().exists():
        _launchctl("bootout", f"gui/{os.getuid()}/{LABEL}")
        writer.remove_file(plist_path())
        stopped = True
    state = running_state()
    if state:
        _terminate(state)
        stopped = True
    return [Note("info", _("[green]bridge:[/green] token bridge stopped"))] if stopped else []


def probe(profile: Profile) -> tuple[str, str]:
    """Fetch a token through the bridge, as a library would: ('ok', ''), ('reauth', why) or ('down', why)."""
    url = f"http://{profile.bridge_address}/computeMetadata/v1/instance/service-accounts/default/token"
    request = urllib.request.Request(url, headers={"Metadata-Flavor": "Google"})
    try:
        with urllib.request.urlopen(request, timeout=PROBE_TIMEOUT) as response:
            data = json.loads(response.read().decode())
        return ("ok", "") if data.get("access_token") else ("down", "no token")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode(errors="replace").strip()
        return ("reauth", body) if exc.code == 503 else ("down", body or f"HTTP {exc.code}")
    except Exception as exc:
        return "down", str(getattr(exc, "reason", exc))
