"""What ``arcade deploy`` prints about a settled rollout: why it failed, or the sign-in it needs."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable
from urllib.parse import quote

from rich.text import Text

from arcade_cli.console import console
from arcade_cli.context import active_dashboard_path, try_resolve_active_context

_REDACTED = "[REDACTED]"

# A shorter value, such as a port or a flag, also turns up inside unrelated words and
# numbers, so it is redacted only where it stands alone. The Engine's own redaction starts at the same length.
_MIN_LENGTH_TO_MATCH_ANYWHERE = 10

# --secrets all also sends .env settings such as DEBUG=1. Redacting those would strip exit codes
# and line numbers from the reason, and seeing them gives nothing away.
_MIN_LENGTH_TO_MATCH = 4


def print_failure_reason(error: str, secrets: Iterable[str]) -> None:
    """Print the Engine's reason for a failed release, without the values in ``secrets``.

    The reason can carry the server's own output, so it is printed as plain text: no Rich
    markup, no wrapping, and no terminal control sequences.
    """
    console.print("\nReason:", style="bold")
    for line in _redact(_plain(error), secrets).strip("\n").split("\n"):
        console.print(Text(f"  {line}"), soft_wrap=True)


def print_sign_in_needed(engine_url: str, server_name: str) -> None:
    """Say the server has no tools until someone signs in, and link to where they can."""
    active = try_resolve_active_context()
    # An API key doesn't say which project it belongs to, and a saved login's may be another.
    project_path = "" if active is None or active.is_ci else active_dashboard_path()
    # The saved dashboard belongs to the saved engine; --host may have picked another.
    if active is not None and active.dashboard_url and active.engine_url == engine_url:
        dashboard = active.dashboard_url.rstrip("/")
    else:
        dashboard = f"{engine_url.rstrip('/')}/dashboard"

    console.print(
        "\n[!] This server needs a sign-in before its tools are available. "
        "Sign in from its dashboard page:",
        style="yellow",
        markup=False,
    )
    link = f"{dashboard}{project_path}/servers/{quote(server_name, safe='')}"
    console.print(f"  {link}", markup=False, highlight=False, soft_wrap=True)
    if not project_path:
        console.print(
            "  If it opens another project, switch to the one this API key belongs to.",
            style="yellow",
        )


def _plain(text: str) -> str:
    """``text`` with ``\\n`` line endings and no terminal control sequences."""
    lines = (Text.from_ansi(line).plain for line in text.splitlines())
    return "\n".join(
        "".join(char for char in line if char == "\t" or unicodedata.category(char) != "Cc")
        for line in lines
    )


def _redact(text: str, secrets: Iterable[str]) -> str:
    """Replace exact copies of each secret, and of each long line of a multi-line one.

    The Engine withholds a deployment's secrets from its output too, but not in every
    release, and the CLI knows the values it just sent.
    """
    values: set[str] = set()
    for secret in secrets:
        value = _plain(secret).strip()
        values.add(value)
        # The reason keeps only the last lines of the output, which can start mid-secret.
        lines = (line.strip() for line in value.split("\n"))
        values.update(line for line in lines if len(line) >= _MIN_LENGTH_TO_MATCH_ANYWHERE)
    # Longest first, so a secret that contains another is replaced whole.
    patterns = [
        re.escape(value)
        if len(value) >= _MIN_LENGTH_TO_MATCH_ANYWHERE
        else rf"(?<!\w){re.escape(value)}(?!\w)"
        for value in sorted(values, key=len, reverse=True)
        if len(value) >= _MIN_LENGTH_TO_MATCH
    ]
    if not patterns:
        return text
    return re.sub("|".join(patterns), _REDACTED, text)
