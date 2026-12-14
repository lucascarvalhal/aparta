"""Update checks and self-update."""

from __future__ import annotations

import json
import shutil
import re
import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

from rich.console import Console

from . import __version__
from .i18n import _
from .config import read_json, read_setting, setting_path, write_json, write_setting
from .profiles import load_profiles

console = Console()

CHECK_INTERVAL_SECONDS = 60 * 60
BACKGROUND_INTERVAL_SECONDS = 10 * 60
UPDATER_LABEL = "dev.aparta.updater"
NOTICE_SETTING = "updated-notice"
PYPI_URL = "https://pypi.org/pypi/aparta/json"
UPDATE_MODES = ("auto", "manual", "off")


def update_mode() -> str:
    """'auto', 'manual' (default) or 'off'."""
    env = os.environ.get("APARTA_UPDATES")
    if env in UPDATE_MODES:
        return env
    return read_setting("updates", allowed=UPDATE_MODES, default="manual")


def saved_update_mode() -> str:
    """The mode the user chose, ignoring APARTA_UPDATES, which aparta also sets to silence checks in its own subprocesses."""
    return read_setting("updates", allowed=UPDATE_MODES, default="manual")


def set_update_mode(mode: str) -> None:
    write_setting("updates", mode)
    from .fsutil import SafeWriter

    ensure_updater(SafeWriter(dry_run=False, verbose=False))


def update_mode_saved() -> bool:
    return setting_path("updates").exists()


def fetch_latest_version(timeout: float = 2.0) -> str:
    try:
        with urllib.request.urlopen(PYPI_URL, timeout=timeout) as response:
            return json.load(response)["info"]["version"]
    except Exception:
        return ""


def _is_newer(latest: str, current: str) -> bool:
    def parse(v: str) -> tuple:
        try:
            return tuple(int(x) for x in v.split("."))
        except ValueError:
            return ()

    return bool(parse(latest)) and parse(latest) > parse(current)


def check_for_update(force: bool = False, max_age: int = CHECK_INTERVAL_SECONDS) -> str:
    """Newest version when an update exists, '' otherwise. Cached for `max_age` seconds."""
    if update_mode() == "off" and not force:
        return ""
    now = time.time()
    data = {} if force else read_json("update-check.json")
    if now - data.get("checked_at", 0) < max_age:
        latest = data.get("latest", "")
        return latest if _is_newer(latest, __version__) else ""
    latest = fetch_latest_version()
    write_json("update-check.json", {"checked_at": now, "latest": latest})
    return latest if _is_newer(latest, __version__) else ""


def detect_install_method() -> str:
    """'uv-tool', 'pipx', 'ephemeral' (uvx/npx cache) or 'pip'."""
    location = str(Path(__file__).resolve())
    if "/uv/tools/" in location or "\\uv\\tools\\" in location:
        return "uv-tool"
    if "pipx" in location:
        return "pipx"
    if "/uv/" in location and ("archive-v" in location or "environments-v" in location):
        return "ephemeral"
    return "pip"


def installed_version() -> str:
    """Version of the aparta on PATH, which after an upgrade is the new one."""

    binary = shutil.which("aparta")
    if not binary:
        return ""
    try:
        r = subprocess.run(
            [binary, "--version"],
            capture_output=True,
            text=True,
            timeout=30,
            env={**os.environ, "APARTA_UPDATES": "off"},
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    match = re.search(r"\d+\.\d+\.\d+", r.stdout)
    return match.group(0) if match else ""


def run_update(target: str = "") -> bool:
    """Upgrade aparta in place; True when the upgrade command succeeded."""
    method = detect_install_method()
    commands = {
        "uv-tool": ["uv", "tool", "upgrade", "aparta"],
        "pipx": ["pipx", "upgrade", "aparta"],
        "pip": [sys.executable, "-m", "pip", "install", "--upgrade", "aparta"],
    }
    if method == "ephemeral":
        console.print(_(
            "You run aparta through uvx/npx, so every run already resolves the "
            "latest release; there is nothing to update in place."
        ))
        return True
    command = commands[method]
    console.print(_("Updating with: {cmd}", cmd=" ".join(command)))
    try:
        result = subprocess.run(command, timeout=300)
    except FileNotFoundError:
        console.print(_("[red]{cmd} not found in PATH.[/red]", cmd=command[0]))
        return False
    if result.returncode == 0:
        now = installed_version()
        if now and now == __version__:
            if target and target != now:
                console.print(_(
                    "[yellow]{target} is announced but not installable yet; PyPI's index "
                    "takes a few minutes to catch up. Try again shortly.[/yellow]",
                    target=target,
                ))
                return False
            console.print(_("[green]You are already on the latest version ({current}).[/green]", current=now))
            return True
        if now:
            console.print(_("[green]aparta updated to {version}.[/green]", version=now))
        else:
            console.print(_("[green]aparta updated.[/green]"))
        _reapply_with_new_binary()
        return True
    console.print(_("[red]The update command failed; try it manually.[/red]"))
    return False


def _reapply_with_new_binary() -> None:
    """The running process still has the old code; the freshly installed binary applies the profiles."""
    binary = shutil.which("aparta")
    if not binary or not load_profiles():
        return
    try:
        subprocess.run([binary, "apply", "--all"], timeout=600, env={**os.environ, "APARTA_UPDATES": "off"})
    except (OSError, subprocess.SubprocessError):
        console.print(_("[yellow]Could not reapply the profiles; run `aparta apply --all`.[/yellow]"))


def notify_or_autoupdate(may_update: bool = True) -> None:
    """Startup hook: warn about a new version, or apply it in auto mode when the command may write."""
    latest = check_for_update()
    if not latest:
        return
    if update_mode() == "auto" and not may_update:
        console.print(_("[dim]aparta {latest} is out; it installs on its own shortly, or now with `aparta update`.[/dim]", latest=latest))
    elif update_mode() == "auto":
        console.print(_("[dim]aparta {latest} is out, updating automatically...[/dim]", latest=latest))
        run_update(latest)
    else:
        console.print(_(
            "[yellow]aparta {latest} is available (you have {current}). Run [bold]aparta update[/bold].[/yellow]",
            latest=latest,
            current=__version__,
        ))


def background_capable() -> bool:
    """Only installs aparta owns in place: never a development checkout, never a uvx/npx cache."""
    return detect_install_method() in ("uv-tool", "pipx") and shutil.which("aparta") is not None


def updater_command() -> list[str]:
    return [shutil.which("aparta") or "aparta", "update", "--background"]


def updater_log() -> Path:
    from .config import config_dir

    return config_dir() / "update.log"


def ensure_updater(writer) -> list:
    """Keep the launchd updater installed exactly while automatic updates are on."""
    from . import service
    from .backends import Note

    if not service.services_managed() or writer.dry_run or not service.uses_launchd():
        return []
    if saved_update_mode() == "auto" and background_capable():
        plist = service.render_plist(
            UPDATER_LABEL, updater_command(), updater_log(), interval=BACKGROUND_INTERVAL_SECONDS
        )
        error = service.load_agent(UPDATER_LABEL, plist, writer)
        if error:
            return [Note("warn", _("[yellow]warning:[/yellow] the automatic updater did not start: {error}", error=error))]
        return []
    service.unload_agent(UPDATER_LABEL, writer)
    return []


def _locked() -> bool:
    """True when another background update is running; otherwise take the lock."""
    from . import service

    lock = read_json("update-lock.json")
    if service.pid_alive(lock.get("pid")) and time.time() - lock.get("at", 0) < 30 * 60:
        return True
    write_json("update-lock.json", {"pid": os.getpid(), "at": time.time()})
    return False


def background_update() -> None:
    """One unattended round: check PyPI, upgrade in place and leave a notice for the next command."""
    if saved_update_mode() != "auto" or not background_capable() or _locked():
        return
    try:
        latest = check_for_update(max_age=BACKGROUND_INTERVAL_SECONDS)
        if latest and run_update(latest) and installed_version() == latest:
            write_setting(NOTICE_SETTING, latest)
    finally:
        write_json("update-lock.json", {})


def kick_background() -> None:
    """Without launchd, the agents' session hook starts a background round when the last check is stale."""
    from . import service

    if not service.services_managed() or service.uses_launchd():
        return
    if update_mode() != "auto" or not background_capable():
        return
    if time.time() - read_json("update-check.json").get("checked_at", 0) < BACKGROUND_INTERVAL_SECONDS:
        return
    updater_log().parent.mkdir(parents=True, exist_ok=True)
    with open(updater_log(), "a") as log:
        subprocess.Popen(
            updater_command(), stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True
        )


def pop_update_notice() -> str:
    """The version a background round installed, shown once by the next interactive command."""
    version = read_setting(NOTICE_SETTING)
    if version:
        try:
            setting_path(NOTICE_SETTING).unlink()
        except OSError:
            pass
    return version if version == __version__ else ""
