"""Observer, F1-F5 detector, guarded dispatcher, and autostart utilities for Agent Orchestrator.

This module is only the public entry surface tests and tools import. Helpers live in
their own modules and are imported from there, so the package namespace does not
repeat every internal name (plan §3.1, §7 PR10).
"""

from timbre.detector import detect
from timbre.guard import (
    ActionGuard,
    CmdResult,
    LockViolationError,
    NotifyResult,
    execute_guarded,
    make_ssh_telegram_notifier,
    run_guarded,
    validate_command,
)
from timbre.lector import read_foto
from timbre.models import (
    SCHEMA_VERSION,
    DetectorConfig,
    Foto,
    FotoOk,
    Hecho,
    PendingReport,
    ProjectInfo,
    PrSnapshot,
    ReviewSnapshot,
    SessionSnapshot,
    TurnSnapshot,
    parse_utc_timestamp,
)
from timbre.tick import TickConfig, run_tick

__all__ = [
    "SCHEMA_VERSION",
    "ActionGuard",
    "CmdResult",
    "DetectorConfig",
    "Foto",
    "FotoOk",
    "Hecho",
    "LockViolationError",
    "NotifyResult",
    "PendingReport",
    "ProjectInfo",
    "PrSnapshot",
    "ReviewSnapshot",
    "SessionSnapshot",
    "TickConfig",
    "TurnSnapshot",
    "detect",
    "execute_guarded",
    "make_ssh_telegram_notifier",
    "parse_utc_timestamp",
    "read_foto",
    "run_guarded",
    "run_tick",
    "validate_command",
]
