"""Azure backend: one AZURE_CONFIG_DIR per profile, plus the Azure DevOps PAT kept in the keychain."""

from __future__ import annotations

import base64
import configparser
import io
import json
import os
import re
import subprocess
import urllib.error
import urllib.request
from pathlib import Path

from .. import keychain
from ..config import azure_extension_dir
from ..fsutil import SafeWriter
from ..i18n import _
from ..profiles import Profile, clean_environment
from . import Note

DEVOPS_HOST = "dev.azure.com"
DEVOPS_RESOURCE = "499b84ac-1321-427f-aa17-267ca6975798"
HTTP_TIMEOUT = 20
_ORG = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,49}$")
_PAT = re.compile(r"^[A-Za-z0-9]{20,200}$")


def normalize_org(value: str) -> str:
    """The organization name from a name or any dev.azure.com / visualstudio.com URL; '' when invalid."""
    raw = value.strip().rstrip("/")
    if not raw:
        return ""
    m = re.match(r"^(?:https?://)?(?:[^@/]+@)?dev\.azure\.com/([^/]+)", raw, re.I)
    if m:
        raw = m.group(1)
    else:
        m = re.match(r"^(?:https?://)?([^./]+)\.visualstudio\.com", raw, re.I)
        if m:
            raw = m.group(1)
    return raw if _ORG.match(raw) else ""


def org_url(org: str) -> str:
    return f"https://{DEVOPS_HOST}/{org}"


def valid_pat(value: str) -> bool:
    return bool(_PAT.match(value.strip()))


def pat_account(profile_name: str) -> str:
    return f"azure-devops:{profile_name}"


def read_pat(profile: Profile) -> str:
    return keychain.read(pat_account(profile.name)) if profile.azdo_pat else ""


def store_pat(profile_name: str, pat: str) -> None:
    keychain.store(pat_account(profile_name), pat.strip())


def forget_pat(profile_name: str) -> bool:
    return keychain.delete(pat_account(profile_name))


def azure_env(profile: Profile) -> dict[str, str]:
    return {
        "AZURE_CONFIG_DIR": str(profile.azure_config_dir),
        "AZURE_EXTENSION_DIR": str(azure_extension_dir()),
    }


def devops_defaults_path(profile: Profile) -> Path:
    return profile.azure_config_dir / "azuredevops" / "config"


def render_devops_defaults(existing: str, org: str, project: str) -> str:
    """The extension's defaults file with organization and project set, other keys kept."""
    parser = configparser.ConfigParser(interpolation=None)
    try:
        parser.read_string(existing)
    except configparser.Error:
        parser = configparser.ConfigParser(interpolation=None)
    if not parser.has_section("defaults"):
        parser.add_section("defaults")
    parser.set("defaults", "organization", org_url(org))
    if project:
        parser.set("defaults", "project", project)
    elif parser.has_option("defaults", "project"):
        parser.remove_option("defaults", "project")
    out = io.StringIO()
    parser.write(out)
    return out.getvalue()


def apply_azure(profile: Profile, writer: SafeWriter) -> list[Note]:
    notes: list[Note] = []
    if not (profile.azure_account or profile.azdo_org):
        return notes
    target = profile.azure_config_dir
    if not target.exists():
        if writer.dry_run:
            notes.append(Note("info", _("[yellow]--dry-run[/yellow] would create {dst}", dst=target)))
        else:
            target.mkdir(parents=True, exist_ok=True)
            notes.append(Note("info", _("[green]created:[/green] {dst}", dst=target)))
    if profile.azdo_org:
        path = devops_defaults_path(profile)
        existing = path.read_text() if path.exists() else ""
        writer.write_text(path, render_devops_defaults(existing, profile.azdo_org, profile.azdo_project))
        notes.append(Note("info", _("[green]azure devops:[/green] default organization {org}", org=org_url(profile.azdo_org))))
    if profile.azdo_pat and not writer.dry_run and not read_pat(profile):
        notes.append(Note(
            "warn",
            _("[yellow]warning:[/yellow] no Azure DevOps PAT in the keychain for '{name}', run `aparta login {name} --provider azure-devops`.", name=profile.name),
        ))
    return notes


def _az(args: list[str], env: dict[str, str], timeout: int = 30) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["az", *args], env=env, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL
    )


def list_azure_accounts() -> list[str]:
    """Accounts the global Azure CLI is logged into, only to suggest names."""
    env = {k: v for k, v in os.environ.items() if k not in ("AZURE_CONFIG_DIR",)}
    try:
        r = _az(["account", "list", "--all", "--query", "[].user.name", "--output", "json"], env)
    except (OSError, subprocess.SubprocessError):
        return []
    if r.returncode != 0:
        return []
    try:
        names = json.loads(r.stdout or "[]")
    except json.JSONDecodeError:
        return []
    return list(dict.fromkeys(n for n in names if isinstance(n, str) and n))


def signed_in_user(profile: Profile) -> str:
    """The user the profile's isolated Azure CLI is signed in as; '' when none."""
    env = clean_environment(os.environ, azure_env(profile))
    try:
        r = _az(["account", "show", "--query", "user.name", "--output", "tsv"], env)
    except (OSError, subprocess.SubprocessError):
        return ""
    return r.stdout.strip() if r.returncode == 0 else ""


def login_azure(profile: Profile, device_code: bool = True) -> tuple[str, str]:
    """Interactive `az login` inside the profile's own config dir, by device code unless told otherwise: (user, error)."""
    profile.azure_config_dir.mkdir(parents=True, exist_ok=True)
    env = clean_environment(os.environ, azure_env(profile))
    args = ["az", "login", "--allow-no-subscriptions", "--output", "none"]
    if device_code:
        args.append("--use-device-code")
    if profile.azure_tenant:
        args += ["--tenant", profile.azure_tenant]
    try:
        r = subprocess.run(args, env=env)
    except FileNotFoundError:
        return "", _("[red]az not found in PATH.[/red]")
    if r.returncode != 0:
        return "", _("[yellow]Login cancelled or failed; skipping Azure.[/yellow]")
    return signed_in_user(profile), ""


def probe_pat(org: str, pat: str) -> tuple[str, str]:
    """Ask Azure DevOps who the PAT belongs to: ('ok', user), ('invalid', reason) or ('unknown', reason)."""
    request = urllib.request.Request(
        f"{org_url(org)}/_apis/connectionData",
        headers={
            "Authorization": "Basic " + base64.b64encode(f":{pat}".encode()).decode(),
            "Accept": "application/json",
            "X-TFS-FedAuthRedirect": "Suppress",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT) as response:
            body = response.read().decode(errors="replace")
            status = response.status
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            return "invalid", _("PAT expired, revoked or without access to {org}", org=org)
        if exc.code == 404:
            return "invalid", _("organization {org} not found", org=org)
        return "unknown", f"HTTP {exc.code}"
    except Exception as exc:
        return "unknown", str(getattr(exc, "reason", exc))
    if status != 200:
        return "invalid", _("PAT expired, revoked or without access to {org}", org=org)
    try:
        user = json.loads(body).get("authenticatedUser") or {}
    except json.JSONDecodeError:
        return "invalid", _("PAT expired, revoked or without access to {org}", org=org)
    name = user.get("providerDisplayName") or ""
    if not user.get("id") or user.get("id") == "00000000-0000-0000-0000-000000000000":
        return "invalid", _("PAT expired, revoked or without access to {org}", org=org)
    return "ok", name


def credential_response(profile: Profile, request: dict[str, str]) -> dict[str, str]:
    """Answer a git credential `get` for Azure DevOps hosts with the profile's PAT; {} otherwise."""
    if request.get("protocol") != "https":
        return {}
    host = request.get("host", "").lower()
    if host != DEVOPS_HOST and not host.endswith(".visualstudio.com"):
        return {}
    pat = read_pat(profile)
    if not pat:
        return {}
    return {"username": request.get("username") or "pat", "password": pat}
