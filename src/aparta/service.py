"""Background agents under launchd: the token bridge and the auto-updater."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path
from xml.sax.saxutils import escape

from .fsutil import SafeWriter


def services_managed() -> bool:
    """APARTA_SERVICES=off leaves every background agent alone, which the tests rely on."""
    return os.environ.get("APARTA_SERVICES", "").lower() != "off"


def uses_launchd() -> bool:
    return sys.platform == "darwin" and shutil.which("launchctl") is not None


def launchctl(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["launchctl", *args], capture_output=True, text=True, timeout=30)


def agent_path(label: str) -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{label}.plist"


def service_path() -> str:
    """The PATH an agent runs with: the installing shell's, so gcloud and uv resolve as they do for you."""
    return os.environ.get("PATH") or "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"


def render_plist(label: str, args: list[str], log: Path, interval: int = 0) -> str:
    """A KeepAlive agent, or one launchd runs every `interval` seconds."""
    program = "\n".join(f"\t\t<string>{escape(arg)}</string>" for arg in args)
    schedule = (
        f"\t<key>StartInterval</key>\n\t<integer>{interval}</integer>\n"
        if interval
        else "\t<key>KeepAlive</key>\n\t<true/>\n"
    )
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
\t<key>Label</key>
\t<string>{label}</string>
\t<key>ProgramArguments</key>
\t<array>
{program}
\t</array>
\t<key>EnvironmentVariables</key>
\t<dict>
\t\t<key>PATH</key>
\t\t<string>{escape(service_path())}</string>
\t</dict>
\t<key>RunAtLoad</key>
\t<true/>
{schedule}\t<key>StandardErrorPath</key>
\t<string>{escape(str(log))}</string>
\t<key>StandardOutPath</key>
\t<string>{escape(str(log))}</string>
</dict>
</plist>
"""


def load_agent(label: str, plist: str, writer: SafeWriter, restart: bool = False) -> str:
    """Write the agent and (re)load it when it changed or a restart is asked; returns launchctl's error, if any."""
    changed = writer.write_text(agent_path(label), plist)
    if not (changed or restart):
        return ""
    domain = f"gui/{os.getuid()}"
    launchctl("bootout", f"{domain}/{label}")
    r = launchctl("bootstrap", domain, str(agent_path(label)))
    return r.stderr.strip() if r.returncode != 0 else ""


def unload_agent(label: str, writer: SafeWriter) -> bool:
    if not agent_path(label).exists():
        return False
    launchctl("bootout", f"gui/{os.getuid()}/{label}")
    writer.remove_file(agent_path(label))
    return True


def pid_alive(pid: object) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True
