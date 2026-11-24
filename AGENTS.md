# goncloud-timbre

Timbre observes Agent Orchestrator and GitHub from a scheduled task and wakes the
coordinator session with `ao send`. It never works on the project itself.

Run everything from the repository root:

```
python -m unittest discover -s tests -q                       # the whole suite
python -m timbre tick --state-dir <dir> --dry-run --json       # one tick, no sends
python -m timbre detect --foto <foto.json> --prev-foto <prev.json> --json
python -m timbre rules check <project-id> --json
python -m timbre rules sync <project-id> --dry-run --json
```

`tests/fixtures/` holds trimmed, redacted copies of real `ao session get` payloads.
Keep every fixture traceable to the case it came from and free of paths, commands
content, client names and tokens: redact the leaves, keep the container types.

## Invariants

- The only outward action is `ao send --steer` to a live orchestrator of the same
  project, plus the fixed Telegram channel for David. Never to a worker, never
  `spawn`, `kill`, `merge` or `automation`.
- The tick must not die on a value it has never seen. An unknown `activity`, an
  unknown or undated turn, or a missing `turns` key degrades to "unknown", never to
  an exception or a `cli_contract_error`.
- One fact, one `fact_key` per episode. The key carries whatever defines the
  episode: the newest transcript entry, the turn id, the PR head, the report id.
- Timbre reads AO's public CLI. The one exception is AO's own database, opened
  `mode=ro`, for the reports AO stores and never delivers; nothing else touches it.
  Writes go through `state.atomic_write_json`.

## Rules and what enforces them

Nothing below is advice: each row names the code or test that fails when it is
broken. When a correction lands, add the rule here with its enforcement, or drop it
once the mistake cannot happen.

| Rule | Enforced by |
| --- | --- |
| A worker's progress comes from new transcript entries, not from AO's `activity` flag | `SessionSnapshot.progress` + `F6_worker_hung` in `timbre/detector.py`; `tests/test_timbre.py::TestHungTurnFromTheRealStop`, `tests/test_detector.py::TestHungTurnAndCutTurn` |
| AO cutting a turn for silence must wake the coordinator once | `F7_turn_cut`; `tests/test_timbre.py::TestHungTurnFromTheRealStop::test_a_cut_turn_wakes_the_coordinator_even_with_the_next_turn_running` |
| An unseen or missing AO value degrades to unknown and never aborts the tick | `timbre/lector.py` (`RAW_ACTIVITY_STATES`, `_parse_turns`, `_parse_progress`); `tests/test_lector.py::TestTurnReading` |
| A background command carries a timeout and cannot read stdin | the worker applies it: `rules/worker.md` §Comandos en segundo plano, synced into the project by `timbre rules sync`. Timbre cannot look inside a shell, so `F6`/`F7` only report the silence or the cut that a command ignoring the rule leaves behind |
| One fact sounds once per episode | `sent_keys` + `fact_client_message_id` in `timbre/dispatch.py`; `test_hung_turn_wakes_the_coordinator_once_with_the_real_fixture` |
| A quota incident keeps one wait and one Telegram until a healthy turn. Visible quota failures and healthy turns are ordered by completion time, and a new incident takes over in the same tick. | `_apply_quota_waits` + `_finalize_quota_backs` in `timbre/dispatch.py`; `tests/test_timbre.py::TestQuotaIncidentTransitions` and `TestQuotaWakeAndReplay` |
| A quota hour is read from the whole error, never a truncated one | `TURN_TRANSCRIPT_CAP`, `TURN_TRANSCRIPT_FULL_CAP`, `_quota_error_lost_its_middle` in `timbre/lector.py`; `test_a_truncated_quota_error_is_read_again_without_cap` |
| F6 never claims silence it could not see | `progress_covers_turn` in `timbre/lector.py` and `unknown_progress` in `timbre/detector.py`; `tests/test_timbre.py::TestTheFalseSilenceOf20261124` |
| A report AO never delivered is news even when no turn moved | `F8_worker_report` in `timbre/detector.py`; `tests/test_timbre.py::TestTheReportThatNeverWokeAnyone`, `tests/test_detector.py::TestTheReportTheCoordinatorNeverSaw` |
| Reading AO's stored reports is read-only and never stops the tick | `_read_pending_reports` (`mode=ro`, errors into `Foto.reports_error`) in `timbre/lector.py`; `tests/test_lector.py::TestThePendingReportsRead` |
| Only `ao send` to a live orchestrator of the project | `ActionGuard` in `timbre/dispatch.py`; `tests/test_guard.py` |
| The synced rules live in `rules/` and reach a project only through `timbre rules sync` | `timbre/rules.py`; `tests/test_rules.py` |
| Alerts are plain Spanish with machine, project and session; telemetry times in UTC | `timbre/dispatch.py` text assertions in `tests/test_timbre.py` |
| No secrets, tokens or client names in code, commits, fixtures or reports | redacted fixtures; review |

Tests call the public entry points (`read_foto`, `detect`, `run_tick`) and assert
literal expected values. A test that still passes when a function returns `None`
does not count as coverage.
