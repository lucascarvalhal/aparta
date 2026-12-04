"""Interactive prompts shared by the wizard and the commands that ask before acting."""

from __future__ import annotations

import sys

from .i18n import _

SKIP = "(skip)"


def flush_stdin() -> None:
    """Drop stray bytes pending on stdin before handing the terminal to a prompt."""
    try:
        import termios

        termios.tcflush(sys.stdin.fileno(), termios.TCIFLUSH)
    except Exception:
        pass


def confirm(question: str, default: bool = False) -> bool:
    """Yes/no with localized keys: y/N in English, s/N in Portuguese."""
    import questionary

    yes = _("y")
    answer = questionary.text(f"{question} ({yes}/n)", qmark="").ask()
    if answer is None:
        raise KeyboardInterrupt
    answer = answer.strip().lower()
    if not answer:
        return default
    return answer[0] in (yes, "y", "s")


def choose(
    question: str,
    options: list[str],
    sentinels: tuple[str, ...] = (SKIP,),
    default: str = "",
) -> str:
    """Select over options plus translated sentinel actions; '' when skipped."""
    import questionary

    choices = [questionary.Choice(o, value=o) for o in options]
    choices += [questionary.Choice(_(s), value=s) for s in sentinels]
    default_choice = next((c for c in choices if default and c.value == default), None)
    answer = questionary.select(question, choices=choices, default=default_choice, qmark="").ask()
    if answer is None:
        raise KeyboardInterrupt
    return "" if answer == SKIP else answer


def _answer(prompt):
    answer = prompt.ask()
    if answer is None:
        raise KeyboardInterrupt
    return answer


def text(question: str, default: str = "", validate=None) -> str:
    import questionary

    return _answer(questionary.text(question, default=default, validate=validate, qmark="")).strip()


def secret(question: str) -> str:
    """Hidden input, for tokens that must not echo on screen."""
    import questionary

    return _answer(questionary.password(question, qmark="")).strip()


def path(question: str, default: str = "") -> str:
    import questionary

    return _answer(questionary.path(question, default=default, qmark="")).strip()


def select(question: str, choices: list[tuple[str, object]], default: object = None):
    """Pick one value from (label, value) pairs."""
    import questionary

    options = [questionary.Choice(label, value=value) for label, value in choices]
    default_choice = next((c for c in options if default is not None and c.value == default), None)
    return _answer(questionary.select(question, choices=options, default=default_choice, qmark=""))


def checkbox(question: str, choices: list[tuple[str, object, bool]]) -> list:
    """Pick any number of values from (label, value, checked) triples."""
    import questionary

    options = [questionary.Choice(label, value=value, checked=checked) for label, value, checked in choices]
    return _answer(questionary.checkbox(question, choices=options, qmark=""))
