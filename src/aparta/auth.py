"""Credential health per profile: silent refresh, honest states, one login loop."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

from rich.console import Console
from rich.markup import escape

from .backends import azure
from .backends.aws import aws_sso_expiry, is_sso_profile
from .backends.gcloud import has_adc
from .i18n import _
from . import prompts
from .config import read_json, write_json
from .profiles import Profile, clean_environment
from .providers import canonical_provider, canonical_providers, provider_label

class AuthState(str, Enum):
    OK = "ok"
    REAUTH = "reauth"
    MISSING = "missing"
    UNKNOWN = "unknown"

    @property
    def needs_human(self) -> bool:
        return self in (AuthState.REAUTH, AuthState.MISSING)


OK = AuthState.OK
REAUTH = AuthState.REAUTH
MISSING = AuthState.MISSING
UNKNOWN = AuthState.UNKNOWN

CACHE_TTL_SECONDS = 10 * 60
PROBE_TIMEOUT = 20
TOKEN_ENDPOINT = "https://oauth2.googleapis.com/token"

Rule = tuple[tuple[str, ...], AuthState, Callable[[], str]]

_RULES: tuple[Rule, ...] = (
    (
        (
            "do not currently have an active account",
            "does not have any valid credentials",
            "not logged in",
            "no active account",
        ),
        MISSING,
        lambda: _("no credential stored for this profile"),
    ),
    (
        ("reauthentication", "invalid_rapt", "credentials are invalid"),
        REAUTH,
        lambda: _("session expired by your organization's policy"),
    ),
    (
        ("x-github-sso", "saml enforcement", "sso authorization", "sso session", "single sign-on"),
        REAUTH,
        lambda: _("the organization requires SSO authorization again"),
    ),
    (
        ("invalid_grant", "expired or revoked", "invalid credentials"),
        REAUTH,
        lambda: _("credential revoked or expired"),
    ),
)
_AWS_RULES: tuple[Rule, ...] = (
    (
        ("unable to locate credentials", "could not be found"),
        MISSING,
        lambda: _("no credential stored for this profile"),
    ),
    (
        ("token has expired", "expiredtoken", "sso session", "requires re-authentication"),
        REAUTH,
        lambda: _("session expired; log in again"),
    ),
)
_AZURE_RULES: tuple[Rule, ...] = (
    (
        (
            "interaction_required",
            "aadsts50173",
            "aadsts50076",
            "aadsts50078",
            "aadsts50079",
            "aadsts700082",
            "aadsts70043",
            "aadsts700084",
            "refresh token has expired",
            "token is expired",
        ),
        REAUTH,
        lambda: _("session expired by your organization's policy"),
    ),
    (
        ("az login", "no subscription found", "not logged in"),
        MISSING,
        lambda: _("no credential stored for this profile"),
    ),
)


@dataclass
class AuthStatus:
    provider: str
    state: AuthState
    detail: str = ""
    expires_at: float | None = None
    renewable: bool = False

    def __post_init__(self) -> None:
        self.state = AuthState(self.state)

    @property
    def needs_human(self) -> bool:
        return self.state.needs_human

    @property
    def label(self) -> str:
        return provider_label(self.provider)


def checks_enabled() -> bool:
    return os.environ.get("APARTA_AUTH_CHECK", "").lower() != "off"


def _classify(stderr: str, rules: tuple[Rule, ...] = _RULES) -> tuple[AuthState, str]:
    lowered = stderr.lower()
    for markers, state, detail in rules:
        if any(marker in lowered for marker in markers):
            return state, detail()
    return UNKNOWN, stderr.strip().splitlines()[-1] if stderr.strip() else ""


def _probe_env(profile: Profile) -> dict[str, str]:
    return clean_environment(
        os.environ, {**profile.gcloud_env(), "CLOUDSDK_CORE_DISABLE_PROMPTS": "1"}
    )


def _probe(
    label: str,
    args: list[str],
    env: dict[str, str],
    rules: tuple[Rule, ...] = _RULES,
    stdout_required: bool = True,
) -> AuthStatus:
    """Run a read-only credential probe and turn its outcome into a status."""
    try:
        r = subprocess.run(
            args,
            env=env,
            capture_output=True,
            text=True,
            timeout=PROBE_TIMEOUT,
            stdin=subprocess.DEVNULL,
        )
    except FileNotFoundError:
        return AuthStatus(label, UNKNOWN, _("{cmd} not found", cmd=args[0]))
    except subprocess.TimeoutExpired:
        return AuthStatus(label, UNKNOWN, _("check timed out"))
    if r.returncode == 0 and (r.stdout.strip() or not stdout_required):
        return AuthStatus(label, OK, detail=r.stdout.strip())
    state, detail = _classify(r.stderr, rules)
    return AuthStatus(label, state, detail)


def check_gcloud(profile: Profile) -> AuthStatus | None:
    """Probe the profile's gcloud credential, refreshing it silently."""
    if not profile.gcloud_account:
        return None
    status = _probe(
        "gcloud",
        ["gcloud", "auth", "print-access-token", "--account", profile.gcloud_account],
        _probe_env(profile),
    )
    if status.state == OK:
        return AuthStatus("gcloud", OK, renewable=True)
    return status


def _refresh_adc_like_a_library(adc_path: Path) -> AuthStatus | None:
    """Refresh the ADC the way google-auth does, with no help from gcloud."""
    try:
        data = json.loads(adc_path.read_text())
    except (OSError, json.JSONDecodeError):
        return None
    if data.get("type") != "authorized_user":
        return None
    body = urllib.parse.urlencode(
        {
            "grant_type": "refresh_token",
            "client_id": data.get("client_id", ""),
            "client_secret": data.get("client_secret", ""),
            "refresh_token": data.get("refresh_token", ""),
        }
    ).encode()
    try:
        with urllib.request.urlopen(
            urllib.request.Request(TOKEN_ENDPOINT, data=body), timeout=PROBE_TIMEOUT
        ):
            return AuthStatus("adc", OK, renewable=True)
    except urllib.error.HTTPError as e:
        try:
            err = json.loads(e.read().decode())
        except Exception:
            err = {}
        state, detail = _classify(" ".join(str(v) for v in err.values()))
        return AuthStatus("adc", state, detail or (str(e) if state == UNKNOWN else ""))
    except Exception:
        return AuthStatus("adc", UNKNOWN, _("check timed out"))


def check_adc(profile: Profile) -> AuthStatus | None:
    """Probe the profile's application default credentials, when it has any."""
    if profile.bridge_active:
        return check_bridge(profile)
    if not profile.gcloud_isolated or not has_adc(profile.gcloud_config_dir):
        return None
    status = _refresh_adc_like_a_library(profile.adc_path)
    if status is not None:
        return status
    status = _probe(
        "adc", ["gcloud", "auth", "application-default", "print-access-token"], _probe_env(profile)
    )
    if status.state == OK:
        return AuthStatus("adc", OK, renewable=True)
    return status


def check_bridge(profile: Profile) -> AuthStatus:
    """Fetch a token through the bridge, exactly as Terraform and the SDKs will."""
    from . import bridge

    outcome, detail = bridge.probe(profile)
    if outcome == "ok":
        return AuthStatus("adc", OK, renewable=True)
    if outcome == "reauth":
        return AuthStatus("adc", REAUTH, _("session expired by your organization's policy"))
    return AuthStatus("adc", UNKNOWN, _("token bridge not answering ({detail}); run `aparta apply`", detail=detail))


def check_aws(profile: Profile) -> AuthStatus | None:
    """Probe the AWS profile the way every SDK does: an STS call."""
    if not profile.aws_profile:
        return None
    env = clean_environment(os.environ, {"AWS_PROFILE": profile.aws_profile})
    status = _probe(
        "aws",
        ["aws", "sts", "get-caller-identity", "--output", "json"],
        env,
        rules=_AWS_RULES,
        stdout_required=False,
    )
    if status.state == OK:
        return AuthStatus("aws", OK, expires_at=aws_sso_expiry(profile.aws_profile))
    return status


def check_gh(profile: Profile) -> AuthStatus | None:
    """Probe the profile's GitHub token and confirm it belongs to the expected user."""
    if not profile.gh_user:
        return None
    env = clean_environment(os.environ, {"GH_CONFIG_DIR": str(profile.gh_config_dir)})
    status = _probe("github", ["gh", "api", "user", "--jq", ".login"], env, stdout_required=False)
    if status.state != OK:
        return status
    login = status.detail
    if login and login.lower() != profile.gh_user.lower():
        return AuthStatus(
            "gh", REAUTH, _("logged in as {user}, expected {expected}", user=login, expected=profile.gh_user)
        )
    return AuthStatus("github", OK)


def check_azure(profile: Profile) -> AuthStatus | None:
    """Probe the profile's isolated Azure CLI login and confirm the signed-in user."""
    if not profile.azure_account:
        return None
    env = clean_environment(os.environ, azure.azure_env(profile))
    args = ["az", "account", "get-access-token", "--output", "json"]
    if profile.azdo_org:
        args += ["--resource", azure.DEVOPS_RESOURCE]
    if profile.azure_tenant:
        args += ["--tenant", profile.azure_tenant]
    status = _probe("azure", args, env, rules=_AZURE_RULES)
    if status.state != OK:
        return status
    user = azure.signed_in_user(profile)
    if user and user.lower() != profile.azure_account.lower():
        return AuthStatus(
            "azure", REAUTH, _("logged in as {user}, expected {expected}", user=user, expected=profile.azure_account)
        )
    return AuthStatus("azure", OK, renewable=True)


def check_azure_devops(profile: Profile) -> AuthStatus | None:
    """Ask Azure DevOps whether the profile's PAT from the keychain still works."""
    if not (profile.azdo_org and profile.azdo_pat):
        return None
    pat = azure.read_pat(profile)
    if not pat:
        return AuthStatus("azure-devops", MISSING, _("no PAT in the keychain for this profile"))
    outcome, detail = azure.probe_pat(profile.azdo_org, pat)
    if outcome == "ok":
        return AuthStatus("azure-devops", OK)
    return AuthStatus("azure-devops", REAUTH if outcome == "invalid" else UNKNOWN, detail)


def check_profile(profile: Profile) -> list[AuthStatus]:
    return [
        s
        for s in (
            check_gcloud(profile),
            check_adc(profile),
            check_gh(profile),
            check_aws(profile),
            check_azure(profile),
            check_azure_devops(profile),
        )
        if s is not None
    ]


CACHE_FILE = "auth-check.json"


def _read_cache() -> dict:
    return read_json(CACHE_FILE)


def _write_cache(data: dict) -> None:
    write_json(CACHE_FILE, data)


_LEGACY_PROVIDER_NAMES = {"ADC": "adc", "gh": "github"}


def _statuses_from(entry: dict) -> list[AuthStatus] | None:
    try:
        statuses = [AuthStatus(**status) for status in entry.get("statuses", [])]
    except (TypeError, ValueError):
        return None
    for status in statuses:
        status.provider = _LEGACY_PROVIDER_NAMES.get(status.provider, status.provider)
    return statuses


def read_cached_status(profile: Profile) -> list[AuthStatus] | None:
    """Read cached health without probing, for latency-sensitive shell prompts."""
    entry = _read_cache().get(profile.name)
    if not isinstance(entry, dict) or "statuses" not in entry:
        return None
    return _statuses_from(entry)


def cached_check(profile: Profile, force: bool = False) -> list[AuthStatus]:
    """Probe at most once per TTL per profile; the cache keeps it cheap, APARTA_AUTH_CHECK=off turns it off."""
    if not checks_enabled():
        return []
    cache = _read_cache()
    entry = cache.get(profile.name, {})
    fresh = time.time() - entry.get("checked_at", 0) < CACHE_TTL_SECONDS
    cached = _statuses_from(entry) if not force and fresh else None
    if cached is not None:
        return cached
    statuses = check_profile(profile)
    cache[profile.name] = {
        "checked_at": time.time(),
        "statuses": [{**s.__dict__, "state": s.state.value} for s in statuses],
    }
    _write_cache(cache)
    return statuses


def missing_adc(profile: Profile, providers: set[str]) -> AuthStatus | None:
    """A workspace that enables the ADC is blocked until the isolated file exists."""
    if "adc" in providers and not profile.bridge_active and not profile.adc_path.is_file():
        return AuthStatus("adc", MISSING, _("no credential stored for this profile"))
    return None


def workspace_statuses(
    profile: Profile, providers: set[str], source: list[AuthStatus] | None
) -> list[AuthStatus]:
    """The statuses that matter to a workspace, with a selected but absent ADC counted as missing."""
    statuses = [status for status in (source or []) if status.provider in providers]
    adc = missing_adc(profile, providers)
    if adc is not None and not any(status.provider == "adc" for status in statuses):
        statuses.append(adc)
    return statuses


def problems(profiles: list[Profile]) -> list[tuple[str, AuthStatus]]:
    """(profile name, status) for everything that needs a human."""
    return [
        (profile.name, status)
        for profile in profiles
        for status in cached_check(profile)
        if status.needs_human
    ]


def _interactive(args: list[str], env: dict[str, str], console: Console) -> bool:
    """Run a login command that owns the terminal; False when it fails or is missing."""
    prompts.flush_stdin()
    try:
        return subprocess.run(args, env=env).returncode == 0
    except FileNotFoundError:
        console.print(_("[red]{cmd} not found in PATH.[/red]", cmd=args[0]))
        return False


def _gcloud_env(profile: Profile) -> dict[str, str]:
    return clean_environment(os.environ, profile.gcloud_env())


def _interactive_quiet(args: list[str], env: dict[str, str]) -> bool:
    """Run with the terminal on stdin and stderr, so prompts reach the user, and discard stdout (it carries tokens)."""
    prompts.flush_stdin()
    try:
        return subprocess.run(args, env=env, stdout=subprocess.DEVNULL).returncode == 0
    except FileNotFoundError:
        return False


WEB_REAUTH_MARKER = "to complete reauthentication"


def _run_reauth(args: list[str], env: dict[str, str]) -> tuple[bool, str]:
    """Run with the terminal on stdin so gcloud can ask for the password; echo its prompts, keep its error block for aparta to explain."""
    prompts.flush_stdin()
    try:
        process = subprocess.Popen(args, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    except FileNotFoundError:
        return False, ""
    captured: list[str] = []
    in_error = False
    assert process.stderr is not None
    for line in process.stderr:
        captured.append(line)
        in_error = in_error or line.startswith("ERROR:")
        if not in_error and line.strip():
            sys.stderr.write(line)
            sys.stderr.flush()
    return process.wait() == 0, "".join(captured)


def _gcloud_failure_reason(output: str) -> str:
    """The reason gcloud gives after 'problem refreshing your current auth tokens:', on one line."""
    for line in output.splitlines():
        if "auth tokens:" in line:
            return line.split("auth tokens:", 1)[1].strip().rstrip(".")
    return ""


def _remember_web_reauth(profile: Profile) -> None:
    from .fsutil import SafeWriter
    from .profiles import load_profiles, save_profiles

    profile.gcloud_web_reauth = True
    profiles = load_profiles()
    if profile.name in profiles:
        profiles[profile.name].gcloud_web_reauth = True
        save_profiles(profiles, SafeWriter(dry_run=False, verbose=False))


def _gcloud_terminal_reauth(profile: Profile, console: Console) -> bool:
    """Answer the organization's reauthentication with the account password, in the terminal, no browser."""
    if not sys.stdin.isatty() or profile.gcloud_web_reauth:
        return False
    console.print(
        _(
            "[bold]gcloud ({name}):[/bold] {account}\n[dim]Type this account's password when Google asks for it below; it goes straight to gcloud, aparta never sees or stores it.[/dim]",
            name=profile.name,
            account=profile.gcloud_account,
        )
    )
    args = ["gcloud", "auth", "print-access-token", "--account", profile.gcloud_account]
    ok, output = _run_reauth(args, _gcloud_env(profile))
    if not ok:
        if WEB_REAUTH_MARKER in output:
            _remember_web_reauth(profile)
            console.print(
                _(
                    "[yellow]gcloud:[/yellow] {account} signs in through the organization's SSO, which Google only accepts in the browser; from now on aparta goes straight there.",
                    account=profile.gcloud_account,
                )
            )
        elif output.strip():
            console.print(
                _(
                    "[yellow]gcloud:[/yellow] the login of {account} ended for good (the organization caps how long a session lasts, or the access was revoked), so only a new browser login renews it.",
                    account=profile.gcloud_account,
                )
            )
            reason = _gcloud_failure_reason(output)
            if reason:
                console.print(f"[dim]gcloud: {escape(reason)}[/dim]")
        return False
    status = check_gcloud(profile)
    return status is not None and status.state == OK


def _gcloud_browser_login(profile: Profile, account: str, console: Console) -> bool:
    env = _gcloud_env(profile)
    console.print(_("Opening the Google login for '{account}' (profile {name})...", account=account, name=profile.name))
    if not _interactive(["gcloud", "auth", "login", account], env, console):
        return False
    subprocess.run(
        ["gcloud", "config", "set", "account", account],
        env=env,
        capture_output=True,
        text=True,
        timeout=PROBE_TIMEOUT,
    )
    return True


def _gcloud_login(profile: Profile, console: Console, forced: bool) -> bool:
    if _gcloud_terminal_reauth(profile, console):
        console.print(_("[green]gcloud:[/green] '{account}' reauthenticated in the terminal", account=profile.gcloud_account))
        return True
    if profile.gcloud_web_reauth:
        console.print(
            _(
                "[bold]gcloud ({name}):[/bold] {account}\n[dim]This organization confirms the login through its SSO, which Google only accepts in the browser.[/dim]",
                name=profile.name,
                account=profile.gcloud_account,
            )
        )

    if not _gcloud_browser_login(profile, profile.gcloud_account, console):
        return False
    console.print(_("[green]gcloud:[/green] '{account}' reauthenticated", account=profile.gcloud_account))
    return True


GH_TOKEN_URL = "https://github.com/settings/tokens/new?scopes=repo,read:org,gist&description=aparta-{name}"


def gh_login_with_token(profile: Profile, console: Console) -> str:
    """Paste a token in the terminal instead of the browser flow; returns the user it belongs to."""
    console.print(
        _(
            "[dim]Create a token at {url} (scopes repo, read:org, gist); GitHub no longer accepts passwords in the terminal.[/dim]",
            url=GH_TOKEN_URL.format(name=profile.name),
        )
    )
    token = prompts.secret(_("GitHub token for profile '{name}' (input hidden, empty = cancel):", name=profile.name))
    if not token:
        return ""
    profile.gh_config_dir.mkdir(parents=True, exist_ok=True)
    env = clean_environment(os.environ, {"GH_CONFIG_DIR": str(profile.gh_config_dir)})
    try:
        r = subprocess.run(
            ["gh", "auth", "login", "--hostname", "github.com", "--with-token"],
            input=token,
            env=env,
            capture_output=True,
            text=True,
            timeout=PROBE_TIMEOUT,
        )
    except FileNotFoundError:
        console.print(_("[red]{cmd} not found in PATH.[/red]", cmd="gh"))
        return ""
    if r.returncode != 0:
        console.print(_("[yellow]gh refused the token:[/yellow] {error}", error=(r.stderr or r.stdout).strip()))
        return ""
    who = subprocess.run(
        ["gh", "api", "user", "--jq", ".login"], env=env, capture_output=True, text=True, timeout=PROBE_TIMEOUT
    )
    return who.stdout.strip() if who.returncode == 0 else ""


def _gh_browser_login(profile: Profile, console: Console) -> bool:
    env = clean_environment(os.environ, {"GH_CONFIG_DIR": str(profile.gh_config_dir)})
    console.print(_("Opening the GitHub login for '{user}' (profile {name})...", user=profile.gh_user, name=profile.name))
    return _interactive(["gh", "auth", "login"], env, console)


def _gh_login(profile: Profile, console: Console, forced: bool) -> bool:
    console.print(_("[bold]gh ({name}):[/bold] {user}", name=profile.name, user=profile.gh_user))
    if sys.stdin.isatty() and prompts.select(
        _("How do you want to log in to GitHub?"),
        [(_("Paste a token here in the terminal"), "token"), (_("Browser login"), "browser")],
    ) == "token":
        user = gh_login_with_token(profile, console)
        if not user:
            return False
        if user.lower() != profile.gh_user.lower():
            console.print(
                _("[yellow]gh:[/yellow] this token belongs to {user}, but the profile expects {expected}; use `aparta login {name} --switch --provider gh` to change the account.", user=user, expected=profile.gh_user, name=profile.name)
            )
            return False
    elif not _gh_browser_login(profile, console):
        return False
    console.print(_("[green]gh:[/green] '{user}' reauthenticated", user=profile.gh_user))
    return True


def _aws_login(profile: Profile, console: Console, forced: bool = False) -> bool:
    """Renew what a browser can renew: the SSO session."""
    if not is_sso_profile(profile.aws_profile):
        console.print(
            _(
                "[yellow]aws:[/yellow] profile '{name}' uses static keys; refresh them with `aws configure --profile {name}`",
                name=profile.aws_profile,
            )
        )
        return True
    env = clean_environment(os.environ, {"AWS_PROFILE": profile.aws_profile})
    console.print(_("Opening the AWS SSO login for profile '{name}'...", name=profile.aws_profile))
    if not _interactive(["aws", "sso", "login", "--profile", profile.aws_profile], env, console):
        return False
    console.print(_("[green]aws:[/green] profile '{name}' reauthenticated", name=profile.aws_profile))
    return True


def _azure_login(profile: Profile, console: Console, forced: bool = False) -> bool:
    console.print(
        _("[bold]az ({name}):[/bold] {account}\n[dim]Microsoft requires MFA, so a password alone is not accepted; confirm the code below on any device.[/dim]", name=profile.name, account=profile.azure_account)
    )
    user, error = azure_sign_in(profile, console)
    if error:
        console.print(error)
        return False
    if user and user.lower() != profile.azure_account.lower():
        console.print(
            _(
                "[yellow]az:[/yellow] signed in as {user}, but the profile expects {expected}; run the login again with the right account.",
                user=user,
                expected=profile.azure_account,
            )
        )
        return False
    console.print(_("[green]az:[/green] '{account}' reauthenticated", account=profile.azure_account))
    return True


def azure_sign_in(profile: Profile, console: Console) -> tuple[str, str]:
    """Device code first, so the terminal drives the login; the browser only if the organization blocks it."""
    prompts.flush_stdin()
    user, error = azure.login_azure(profile, device_code=True)
    if user or not sys.stdin.isatty():
        return user, error
    if not prompts.confirm(_("The device code login did not complete. Open the browser login instead?"), default=True):
        return "", error
    prompts.flush_stdin()
    return azure.login_azure(profile, device_code=False)


def ask_and_store_pat(profile: Profile, console: Console) -> bool:
    """Read a PAT without echo, validate it against the organization, keep it in the keychain."""
    from . import keychain

    if not keychain.available():
        console.print(_("[red]No keychain found (macOS Keychain or Linux secret-tool); aparta never stores a PAT in a plain file.[/red]"))
        return False
    console.print(
        _(
            "[dim]Create the PAT at {url}/_usersSettings/tokens (scope Code: Read & write, plus what your agents need).[/dim]",
            url=azure.org_url(profile.azdo_org),
        )
    )
    while True:
        pat = prompts.secret(_("Azure DevOps PAT for '{org}' (input hidden, empty = cancel):", org=profile.azdo_org))
        if not pat:
            return False
        if not azure.valid_pat(pat):
            console.print(_("[yellow]That does not look like a PAT (letters and digits only).[/yellow]"))
            continue
        outcome, detail = azure.probe_pat(profile.azdo_org, pat)
        if outcome == "invalid":
            console.print(_("[yellow]Azure DevOps refused this PAT: {detail}.[/yellow]", detail=detail))
            continue
        if outcome == "unknown" and not prompts.confirm(
            _("Could not validate the PAT now ({detail}). Store it anyway?", detail=detail)
        ):
            continue
        try:
            azure.store_pat(profile.name, pat)
        except keychain.KeychainError as exc:
            console.print(_("[red]The keychain refused the PAT:[/red] {error}", error=exc))
            return False
        who = _(" (user {user})", user=detail) if outcome == "ok" and detail else ""
        console.print(_("[green]azure devops:[/green] PAT stored in the keychain{who}", who=who))
        return True


def _azure_devops_login(profile: Profile, console: Console, forced: bool = False) -> bool:
    if not sys.stdin.isatty():
        console.print(_("Store the PAT with: aparta login {name} --provider azure-devops", name=profile.name))
        return False
    return ask_and_store_pat(profile, console)


def _adc_step(profile: Profile, console: Console, forced: bool) -> bool:
    if profile.wants_bridge and (profile.bridge_active or offer_park_global_adc(console)):
        return _bridge_step(profile, console)
    return _ensure_adc(profile, _gcloud_env(profile), console, announce_ok=True, force=forced)


def offer_park_global_adc(console: Console) -> bool:
    """The global ADC shadows the bridge for Go and Node; parking it needs the user's yes."""
    from .config import global_adc_path

    if not sys.stdin.isatty():
        return False
    console.print(
        _(
            "[yellow]ADC:[/yellow] today Terraform and the Node and Go SDKs use the global ADC at {path}, which only renews by opening the browser.",
            path=global_adc_path(),
        )
    )
    if not prompts.confirm(
        _("Turn on aparta's browser-free renewal? Your logins (gcloud, SDKs and Terraform) will renew with just your password, right here in the terminal. This turns off the global ADC (the file is kept aside, and `aparta fallback --restore` brings it back)."), default=True
    ):
        return False
    from .fallback import _park_adc
    from .fsutil import SafeWriter

    _park_adc(SafeWriter())
    _reapply_bridge_profiles()
    return True


def _reapply_bridge_profiles() -> None:
    """Switch every bridge profile's repos from the ADC file to the bridge."""
    from .apply import apply_profile
    from .fsutil import SafeWriter
    from .profiles import load_profiles

    profiles = load_profiles()
    writer = SafeWriter()
    for other in profiles.values():
        if other.wants_bridge:
            apply_profile(other, writer, siblings=profiles)


def _bridge_step(profile: Profile, console: Console) -> bool:
    from . import bridge
    from .fsutil import SafeWriter

    bridge.ensure_running(SafeWriter())
    bridge.start_on_demand()
    outcome, detail = "down", ""
    for _attempt in range(10):
        outcome, detail = bridge.probe(profile)
        if outcome != "down":
            break
        time.sleep(0.5)
    if outcome == "ok":
        console.print(
            _("[green]ADC:[/green] SDKs and Terraform take tokens from the bridge at {address}, no browser needed", address=profile.bridge_address)
        )
        return True
    console.print(_("[yellow]ADC:[/yellow] the token bridge did not answer ({detail}); run `aparta doctor {name}`", detail=detail, name=profile.name))
    return False


@dataclass(frozen=True)
class Credential:
    """One credential a profile may hold, with its probe and its interactive renewal."""

    provider: str
    applies: Callable[[Profile], bool]
    check: Callable[[Profile], AuthStatus | None]
    login: Callable[[Profile, Console, bool], bool]
    still_valid: Callable[[Profile], str]


CREDENTIALS: tuple[Credential, ...] = (
    Credential(
        "gcloud",
        lambda p: bool(p.gcloud_account),
        lambda p: check_gcloud(p),
        lambda p, console, forced: _gcloud_login(p, console, forced),
        lambda p: _("[green]gcloud:[/green] '{account}' is still valid; skipping the browser login", account=p.gcloud_account),
    ),
    Credential(
        "adc",
        lambda p: bool(p.gcloud_account and p.gcloud_isolated),
        lambda p: None,
        lambda p, console, forced: _adc_step(p, console, forced),
        lambda p: "",
    ),
    Credential(
        "github",
        lambda p: bool(p.gh_user),
        lambda p: check_gh(p),
        lambda p, console, forced: _gh_login(p, console, forced),
        lambda p: _(
            "[green]gh:[/green] '{user}' is still valid; use `aparta login {name} --provider gh` to force a new login",
            user=p.gh_user,
            name=p.name,
        ),
    ),
    Credential(
        "aws",
        lambda p: bool(p.aws_profile),
        lambda p: check_aws(p),
        lambda p, console, forced: _aws_login(p, console, forced),
        lambda p: _("[green]aws:[/green] profile '{name}' is still valid", name=p.aws_profile),
    ),
    Credential(
        "azure",
        lambda p: bool(p.azure_account),
        lambda p: check_azure(p),
        lambda p, console, forced: _azure_login(p, console, forced),
        lambda p: _(
            "[green]az:[/green] '{account}' is still valid; use `aparta login {name} --provider azure` to force a new login",
            account=p.azure_account,
            name=p.name,
        ),
    ),
    Credential(
        "azure-devops",
        lambda p: bool(p.azdo_org and p.azdo_pat),
        lambda p: check_azure_devops(p),
        lambda p, console, forced: _azure_devops_login(p, console, forced),
        lambda p: _(
            "[green]azure devops:[/green] the PAT is still valid; use `aparta login {name} --provider azure-devops` to replace it",
            name=p.name,
        ),
    ),
)


def login_profile(
    profile: Profile,
    provider: str = "",
    enabled_providers: list[str] | None = None,
) -> bool:
    """Renew every wanted credential of a profile, in the profile's own scope."""
    console = Console()
    forced = canonical_provider(provider) if provider else ""
    if forced:
        wanted = {forced}
    elif enabled_providers is not None:
        wanted = set(canonical_providers(enabled_providers))
    else:
        wanted = {credential.provider for credential in CREDENTIALS}
    ok = True
    for credential in CREDENTIALS:
        if credential.provider not in wanted or not credential.applies(profile):
            continue
        status = None if forced else credential.check(profile)
        if status is not None and status.state == OK:
            console.print(credential.still_valid(profile))
            continue
        if status is not None and not status.needs_human:
            console.print(
                _("{provider} in '{name}': {detail}", provider=provider_label(credential.provider), name=profile.name, detail=status.detail)
            )
            ok = False
            continue
        ok &= credential.login(profile, console, bool(forced))
    cached_check(profile, force=True)
    return ok


def _ensure_adc(
    profile: Profile, env: dict, console: Console, announce_ok: bool = False, force: bool = False
) -> bool:
    """Create or renew the profile's application default credentials."""
    if not profile.gcloud_isolated:
        return True
    exists = has_adc(profile.gcloud_config_dir)
    if force:
        return _run_adc_login(profile, env, console, created=not exists)
    if not exists:
        return _offer_adc(profile, env, console)
    status = check_adc(profile)
    if status is None or status.state == OK:
        if announce_ok:
            console.print(_("[green]ADC:[/green] the application credentials are still valid"))
        return True
    if status.state == UNKNOWN:
        console.print(_("{provider} in '{name}': {detail}", provider=status.label, name=profile.name, detail=status.detail))
        return False
    console.print(_("[yellow]ADC:[/yellow] {detail}; renewing the application credentials...", detail=status.detail))
    return _run_adc_login(profile, env, console, created=False)


def _offer_adc(profile: Profile, env: dict, console: Console) -> bool:
    """A profile with no ADC yet gets the offer to create one, inside its own scope."""
    console.print(
        _("[dim]This profile has no application credentials of its own yet; SDKs and Terraform need them.[/dim]")
    )
    if not sys.stdin.isatty():
        console.print(_("Create them with: aparta login {name}", name=profile.name))
        return True
    if not prompts.confirm(_("Create them now? (opens the browser)"), default=True):
        return True
    return _run_adc_login(profile, env, console, created=True)


def _adc_login_env(env: dict) -> dict:
    """The login env without GOOGLE_APPLICATION_CREDENTIALS, or gcloud stops to ask about it."""
    return {k: v for k, v in env.items() if k != "GOOGLE_APPLICATION_CREDENTIALS"}


def _adc_from_cli_credential(profile: Profile, env: dict) -> bool:
    """Derive the ADC from the cached gcloud credential, with no browser."""
    if not profile.gcloud_account:
        return False
    try:
        r = subprocess.run(
            [
                "gcloud",
                "auth",
                "login",
                profile.gcloud_account,
                "--update-adc",
                "--brief",
                "--no-launch-browser",
                "--quiet",
            ],
            env=_adc_login_env(env),
            capture_output=True,
            text=True,
            timeout=PROBE_TIMEOUT * 4,
            stdin=subprocess.DEVNULL,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return False
    if r.returncode != 0:
        return False
    status = check_adc(profile)
    return status is not None and status.state == OK


def _run_adc_login(profile: Profile, env: dict, console: Console, created: bool) -> bool:
    if _adc_from_cli_credential(profile, env):
        console.print(_("[green]ADC:[/green] application credentials derived from the gcloud login, no browser needed"))
        succeeded = True
    else:
        if profile.gcloud_account:
            console.print(_("[dim]In the browser, pick the account {account}.[/dim]", account=profile.gcloud_account))
        succeeded = _interactive(
            ["gcloud", "auth", "application-default", "login", "--quiet"], _adc_login_env(env), console
        )
    if not succeeded or not has_adc(profile.gcloud_config_dir):
        console.print(
            _("[yellow]The ADC login did not complete; run `aparta login {name}` to try again.[/yellow]", name=profile.name)
        )
        return False
    if not created:
        console.print(_("[green]gcloud:[/green] application credentials renewed"))
        return True
    console.print(_("[green]gcloud:[/green] application credentials created for this profile"))
    from .apply import apply_profile
    from .fsutil import SafeWriter
    from .profiles import load_profiles

    apply_profile(profile, SafeWriter(), siblings=load_profiles())
    return True


SWITCHABLE = ("gcloud", "github", "aws", "azure", "azure-devops")


def _persist(profile: Profile) -> None:
    """Save the changed account and reapply the profile so every repo follows it."""
    from .apply import apply_profile
    from .fsutil import SafeWriter
    from .profiles import load_profiles, save_profiles

    profiles = load_profiles()
    profiles[profile.name] = profile
    save_profiles(profiles, SafeWriter())
    apply_profile(profile, SafeWriter(), siblings=profiles)


def _quiet(args: list[str], env: dict[str, str]) -> None:
    try:
        subprocess.run(args, env=env, capture_output=True, text=True, timeout=PROBE_TIMEOUT, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        pass


def _switch_gcloud(profile: Profile, console: Console) -> bool:
    old = profile.gcloud_account
    new = prompts.text(_("New Google account (e-mail):"), default=old, validate=lambda v: "@" in v or _("enter a valid e-mail"))
    if not _gcloud_browser_login(profile, new, console):
        return False
    if profile.gcloud_isolated and old and old.lower() != new.lower():
        _quiet(["gcloud", "auth", "revoke", old, "--quiet"], _gcloud_env(profile))
    profile.gcloud_account = new
    profile.gcloud_web_reauth = False
    _persist(profile)
    if profile.gcloud_isolated:
        _run_adc_login(profile, _gcloud_env(profile), console, created=not has_adc(profile.gcloud_config_dir))
    return True


def _switch_github(profile: Profile, console: Console) -> bool:
    old = profile.gh_user
    env = clean_environment(os.environ, {"GH_CONFIG_DIR": str(profile.gh_config_dir)})
    method = prompts.select(
        _("How do you want to log in to GitHub?"),
        [(_("Paste a token here in the terminal"), "token"), (_("Browser login"), "browser")],
    )
    if method == "token":
        user = gh_login_with_token(profile, console)
    else:
        if not _interactive(["gh", "auth", "login"], env, console):
            return False
        who = subprocess.run(["gh", "api", "user", "--jq", ".login"], env=env, capture_output=True, text=True, timeout=PROBE_TIMEOUT)
        user = who.stdout.strip() if who.returncode == 0 else ""
    if not user:
        return False
    if old and old.lower() != user.lower():
        _quiet(["gh", "auth", "logout", "--hostname", "github.com", "--user", old], env)
    profile.gh_user = user
    _persist(profile)
    return True


def _switch_azure(profile: Profile, console: Console) -> bool:
    old = profile.azure_account
    profile.azure_tenant = prompts.text(
        _("Microsoft Entra tenant (domain or id; empty = the account's default):"), default=profile.azure_tenant
    )
    user, error = azure_sign_in(profile, console)
    if error or not user:
        if error:
            console.print(error)
        return False
    if old and old.lower() != user.lower():
        _quiet(["az", "logout", "--username", old], clean_environment(os.environ, azure.azure_env(profile)))
    profile.azure_account = user
    _persist(profile)
    return True


def _switch_azure_devops(profile: Profile, console: Console) -> bool:
    org = prompts.text(
        _("Azure DevOps organization (name or dev.azure.com URL; empty = none):"),
        default=profile.azdo_org,
        validate=lambda v: bool(azure.normalize_org(v)) or _("enter an organization name or URL"),
    )
    profile.azdo_org = azure.normalize_org(org)
    if not ask_and_store_pat(profile, console):
        return False
    profile.azdo_pat = True
    _persist(profile)
    return True


def _switch_aws(profile: Profile, console: Console) -> bool:
    from .backends.aws import list_aws_profiles

    available = list_aws_profiles()
    if not available:
        console.print(_("[dim]No AWS profile found yet (~/.aws/config).[/dim]"))
        return False
    profile.aws_profile = prompts.select(
        _("AWS profile for this profile:"), [(name, name) for name in available], default=profile.aws_profile
    )
    _persist(profile)
    return _aws_login(profile, console)


_SWITCHERS: dict[str, Callable[[Profile, Console], bool]] = {
    "gcloud": _switch_gcloud,
    "github": _switch_github,
    "aws": _switch_aws,
    "azure": _switch_azure,
    "azure-devops": _switch_azure_devops,
}


def switch_account(profile: Profile, provider: str = "") -> bool:
    """Replace the account or token a profile uses for one provider, then reapply the profile."""
    console = Console()
    applicable = [c.provider for c in CREDENTIALS if c.provider in SWITCHABLE and c.applies(profile)]
    if provider:
        chosen = canonical_provider(provider)
        if chosen == "adc":
            chosen = "gcloud"
        if chosen not in applicable:
            console.print(
                _("[red]Profile '{name}' does not use {provider}; add it with `aparta init` first.[/red]", name=profile.name, provider=provider_label(chosen))
            )
            return False
    elif not applicable:
        console.print(_("[yellow]Profile '{name}' has no account to switch.[/yellow]", name=profile.name))
        return False
    elif len(applicable) == 1:
        chosen = applicable[0]
    else:
        chosen = prompts.select(
            _("Which account do you want to switch in '{name}'?", name=profile.name),
            [(provider_label(p), p) for p in applicable],
        )
    ok = _SWITCHERS[chosen](profile, console)
    if ok:
        console.print(_("[green]{provider}:[/green] profile '{name}' now uses the new credential", provider=provider_label(chosen), name=profile.name))
    cached_check(profile, force=True)
    return ok
