"""Secrets in the OS keychain: macOS Keychain or the Secret Service on Linux, never a plain file."""

from __future__ import annotations

import re
import shutil
import subprocess

SERVICE = "aparta"
TIMEOUT = 20
_SAFE = re.compile(r"^[A-Za-z0-9._:@-]+$")


class KeychainError(RuntimeError):
    """The keychain is unavailable or refused the operation."""


def _check_account(account: str) -> None:
    if not _SAFE.match(account):
        raise KeychainError(f"unsafe keychain account name: {account!r}")


def _run(args: list[str], stdin: str | None = None) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(args, input=stdin, capture_output=True, text=True, timeout=TIMEOUT)
    except (OSError, subprocess.SubprocessError) as exc:
        raise KeychainError(str(exc)) from exc


def _backend() -> str:
    if shutil.which("security"):
        return "macos"
    if shutil.which("secret-tool"):
        return "secret-service"
    return ""


def available() -> bool:
    return bool(_backend())


def store(account: str, secret: str) -> None:
    """Create or replace the secret; it travels through stdin, never the command line."""
    _check_account(account)
    if not secret or "\n" in secret or '"' in secret or "\\" in secret:
        raise KeychainError("the secret is empty or has characters the keychain cannot take")
    backend = _backend()
    if backend == "macos":
        command = f'add-generic-password -U -s {SERVICE} -a "{account}" -w "{secret}"\n'
        r = _run(["security", "-i"], stdin=command)
    elif backend == "secret-service":
        r = _run(
            ["secret-tool", "store", f"--label=aparta {account}", "service", SERVICE, "account", account],
            stdin=secret,
        )
    else:
        raise KeychainError("no keychain found (macOS security or Linux secret-tool)")
    if r.returncode != 0:
        raise KeychainError((r.stderr or r.stdout).strip() or "keychain refused the secret")


def read(account: str) -> str:
    """The stored secret, or '' when there is none or the keychain is unavailable."""
    _check_account(account)
    backend = _backend()
    if backend == "macos":
        args = ["security", "find-generic-password", "-s", SERVICE, "-a", account, "-w"]
    elif backend == "secret-service":
        args = ["secret-tool", "lookup", "service", SERVICE, "account", account]
    else:
        return ""
    try:
        r = _run(args)
    except KeychainError:
        return ""
    return r.stdout.strip() if r.returncode == 0 else ""


def delete(account: str) -> bool:
    """Forget the secret; True when one was removed."""
    _check_account(account)
    backend = _backend()
    if backend == "macos":
        args = ["security", "delete-generic-password", "-s", SERVICE, "-a", account]
    elif backend == "secret-service":
        args = ["secret-tool", "clear", "service", SERVICE, "account", account]
    else:
        return False
    try:
        return _run(args).returncode == 0
    except KeychainError:
        return False
