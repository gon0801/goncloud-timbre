"""The `fact_key` of each alert, built in one place.

A key says what one episode is. Changing a format resends every alert already
delivered under the old one, so each format is pinned by a test with a literal.
"""

from __future__ import annotations

from datetime import datetime

from timbre.models import format_utc_timestamp


def drift(machine: str, ao_version: str, template: str) -> str:
    """AO answered a command in a shape Timbre does not know: one alert per template.

    The template carries no ids (`ao review ls <session> --json`), so one drift sounds
    once per machine and AO version, not once per session (B2). A global command's
    template is the command itself, so its key is the one it always had.
    """
    return f"cli_drift:{machine}:{ao_version}:{template}"


def unreadable(machine: str, project_id: str, since: datetime) -> str:
    """A project left unread since `since`: one alert per episode (plan §3.4)."""
    return f"unreadable:{machine}:{project_id}:{format_utc_timestamp(since)}"
