"""Foto and session builders shared by the split detector tests."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
import io
import json
from pathlib import Path
import tempfile
import unittest

from timbre import (
    SCHEMA_VERSION,
    DetectorConfig,
    Foto,
    Hecho,
    PendingReport,
    ProjectInfo,
    PrSnapshot,
    ReviewSnapshot,
    SessionSnapshot,
    TurnSnapshot,
    detect,
    parse_utc_timestamp,
)
from timbre.cli import EXIT_CLI_CONTRACT_ERROR, EXIT_DAEMON_OFFLINE, EXIT_OK, main
from timbre.ledger import Baseline
from timbre.decide import fact_client_message_id, plan_notices as _plan_notices
from timbre.lector import CmdResult
from timbre.models import KINDS


def _ts(raw: str) -> datetime:
    return parse_utc_timestamp(raw)


def _make_foto(
    captured_at: datetime,
    *,
    projects: tuple[ProjectInfo, ...] = (),
    sessions: tuple[SessionSnapshot, ...] = (),
    reviews: tuple[ReviewSnapshot, ...] = (),
    open_prs: tuple[PrSnapshot, ...] = (),
    pending_reports: tuple[PendingReport, ...] = (),
    machine: str = "macbook-pro",
    ao_version: str = "0.15.3",
) -> Foto:
    return Foto(
        schema_version=SCHEMA_VERSION,
        machine=machine,
        ao_version=ao_version,
        captured_at=captured_at,
        projects=projects,
        sessions=sessions,
        reviews=reviews,
        open_prs=open_prs,
        pending_reports=pending_reports,
    )


def _session(
    session_id: str,
    project_id: str,
    *,
    role: str = "worker",
    status: str = "idle",
    activity: str = "idle",
    is_terminated: bool = False,
    last_activity_at: datetime,
    updated_at: datetime | None = None,
    pr_numbers: tuple[int, ...] = (),
) -> SessionSnapshot:
    return SessionSnapshot(
        id=session_id,
        project_id=project_id,
        role=role,  # type: ignore[arg-type]
        status=status,
        activity=activity,  # type: ignore[arg-type]
        is_terminated=is_terminated,
        last_activity_at=last_activity_at,
        updated_at=last_activity_at if updated_at is None else updated_at,
        pr_numbers=pr_numbers,
    )


def _sha(pr: int) -> str:
    return f"{pr}cafe".ljust(40, "f")


__all__ = ["_make_foto", "_session", "_sha", "_ts"]
