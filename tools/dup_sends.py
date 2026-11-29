#!/usr/bin/env python3
"""Find a fact delivered twice in a Timbre `events.jsonl` (deploy check of wave 2, §8).

    python3 tools/dup_sends.py <state_dir>/events.jsonl --since 2026-11-29T18:00:00Z

A fact is delivered to the coordinator by a `sent` or a `recovered` event and to
David by a `notified_david` or a `david_retry_sent` event. Any `fact_key` with two
deliveries of the same kind since `--since` is a duplicate. Events without a
`fact_key` (the quota notice logs only its project) are counted, never matched.

Prints a JSON summary. Exit 0 with no duplicate, 1 with any, 2 on unreadable input.
Standard library only.
"""

from __future__ import annotations

import argparse
from collections import defaultdict
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
from typing import Any

COORDINATOR = frozenset({"sent", "recovered"})
DAVID = frozenset({"notified_david", "david_retry_sent"})


def parse_ts(raw: str) -> datetime:
    parsed = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def find_duplicates(lines: list[str], since: datetime) -> dict[str, Any]:
    deliveries: dict[tuple[str, str], list[str]] = defaultdict(list)
    without_key = 0
    unreadable = 0
    considered = 0
    for line in lines:
        if not line.strip():
            continue
        try:
            event = json.loads(line)
            at = parse_ts(str(event["ts"]))
        except (ValueError, KeyError, TypeError):
            unreadable += 1
            continue
        name = event.get("event")
        channel = "coordinator" if name in COORDINATOR else "david" if name in DAVID else None
        if channel is None or at < since:
            continue
        considered += 1
        key = event.get("fact_key")
        if not isinstance(key, str) or not key:
            without_key += 1
            continue
        deliveries[(channel, key)].append(f"{event['ts']} {name}")
    duplicates = [
        {"channel": channel, "fact_key": key, "deliveries": seen}
        for (channel, key), seen in sorted(deliveries.items())
        if len(seen) > 1
    ]
    return {
        "since": since.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "deliveries": considered,
        "without_fact_key": without_key,
        "unreadable_lines": unreadable,
        "duplicates": duplicates,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("events", type=Path)
    parser.add_argument("--since", required=True, help="UTC instant, e.g. 2026-11-29T18:00:00Z")
    args = parser.parse_args(argv)
    try:
        since = parse_ts(args.since)
        lines = args.events.read_text(encoding="utf-8").splitlines()
    except (OSError, ValueError) as exc:
        print(json.dumps({"error": str(exc)}))
        return 2
    summary = find_duplicates(lines, since)
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return 1 if summary["duplicates"] else 0


if __name__ == "__main__":
    sys.exit(main())
