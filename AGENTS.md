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
python3 tools/replay_diff.py --base <sha> --seeds 500 --state-bytes  # base vs working tree, tick by tick, state.json included; <sha> = the commit the change starts from (0ff120c for the rest of wave 1), never c46fabe
python3 tools/dup_sends.py <state_dir>/events.jsonl --since <ts> # a fact delivered twice
python3 -I tools/redact_state.py <state_dir> <out_dir> machine-<name>
```

`tests/fixtures/` holds trimmed, redacted copies of real `ao session get` payloads.
Keep every fixture traceable to the case it came from and free of paths, commands
content, client names and tokens: redact the leaves, keep the container types.

## Invariants

- The only outward action is `ao send --steer` to a live orchestrator of the same
  project, plus the fixed Telegram channel for David. Never to a worker, never
  `spawn`, `kill`, `merge` or `automation`.
- The tick must not die on a value it has never seen. An unknown or missing
  `activity`, an unknown or undated turn, or a missing `turns` key degrades to
  "unknown", never to an exception or a `cli_contract_error`; a session with a role
  Timbre does not know is ignored. Whatever of one project or session cannot be read
  leaves that project unread for the tick (a `PROJECT` gap), never the whole tick:
  only AO down, a global read, or the third transient item read stops it.
- One fact, one `fact_key` per episode. The key carries whatever defines the
  episode: the newest transcript entry, the turn id, the PR head, the report id.
  Every key is built by its function in `timbre/keys.py`; a format never changes,
  because a new format resends what was already delivered.
- What is decided per fact kind (destinations, the memory it is measured against,
  streak, F8 coverage and absorption, grouping, quota bypass, alert phase) is one row
  of `KINDS` in `timbre/models.py`, and nowhere else.
  A CI edge is not a row: it stays alive while a filter holds its fact or its mark
  says it was not delivered (`Plan.kept_ci` in `timbre/decide.py`).
- Timbre reads AO's public CLI. The one exception is AO's own database, opened
  `mode=ro`, for the reports AO stores and never delivers; nothing else touches it.
  Writes go through `store.atomic_write_json`.
- `state.quota_wait` holds every provider stop of a project, whatever its kind.
  `kind` (`quota_with_time`, `balance`, `unknown`) decides what the notice may
  promise and how often the coordinator is touched.
- What runs in production is a separate clone of `main`, never a build branch.

## Where the tick runs: production folder

Each machine runs the tick from a production clone that only moves at a deploy.
Nothing is built there: `git status` stays clean, and the build folder is free to
sit on any branch.

| Machine | Production folder | Build folder |
| --- | --- | --- |
| Gon-PC | `C:\Users\ehven\timbre-produccion` | `C:\dev\goncloud-timbre` |
| MacBook Pro | `/Users/dn/timbre-produccion` | `/Users/dn/dev/goncloud-timbre` |
| Mac Mini | `/Users/gon/timbre-produccion` | `/Users/gon/dev/goncloud-timbre` |

Poner en marcha, in order, on each machine:

1. First time only, clone it: `git clone https://github.com/gon0801/goncloud-timbre.git <production>`.
2. Move it to `main`, only with the merge already on the remote:
   `git -C <production> fetch origin && git -C <production> checkout main && git -C <production> pull --ff-only`.
3. Point the task at that folder, from inside it (so the installer is the code it
   installs), once, and again after any move:
   - Gon-PC: `C:\Python314\python.exe -m timbre autostart install --repo-dir "C:\Users\ehven\timbre-produccion" --json`
   - macOS: `<python> -m timbre autostart install --repo-dir "/Users/<user>/timbre-produccion" --json`,
     with the same interpreter the LaunchAgent should run.
4. Check the next tick: `commit=<sha>` in the tick registry must equal
   `git -C <production> rev-parse HEAD`, and `status=ok`.

Desde la ola 2, el CLI operativo (`silence`, `rules`) se corre siempre desde la
carpeta de producción, nunca desde la de construcción (que puede estar en otra rama).

## Rules and what enforces them

Nothing below is advice: each row names the code or test that fails when it is
broken. When a correction lands, add the rule here with its enforcement, or drop it
once the mistake cannot happen.

| Rule | Enforced by |
| --- | --- |
| A worker's progress comes from new transcript entries, not from AO's `activity` flag | `SessionSnapshot.progress` + `F6_worker_hung` in `timbre/detector.py`; `tests/test_timbre.py::TestHungTurnFromTheRealStop`, `tests/test_detector_turns.py::TestHungTurnAndCutTurn` |
| AO cutting a turn for silence must wake the coordinator once | `F7_turn_cut`; `tests/test_timbre.py::TestHungTurnFromTheRealStop::test_a_cut_turn_wakes_the_coordinator_even_with_the_next_turn_running` |
| An unseen or missing AO value degrades to unknown and never aborts the tick; a session with an unknown role is ignored, its project is read | `timbre/models.py` (`normalize_review_status`), `timbre/lector.py` (`RAW_ACTIVITY_STATES`, `parse_session_item`, `UnknownRole`, `_parse_review_list`), `timbre/transcripts.py` (`_parse_turns`, `_parse_progress`); `tests/test_lector_turns.py::TestTurnReading`, `tests/test_lector.py::TestReviewStatusAndEnumResilience`, `tests/test_tick_isolation.py::TestTickIsolation::test_missing_activity_degrades_to_unknown`, `tests/test_tick_isolation.py::TestTickIsolation::test_unknown_role_is_ignored_and_both_projects_are_read` |
| A per-project read that fails (`ao project get`, `ao session get`, `ao review ls`, one `session ls` item) leaves its project unread for the tick and the tick goes on: that project is handled exactly like one outside `--only-project`. Only OFFLINE, a global read, or the `TRANSIENT_ITEM_LIMIT`-th transient item read stops the tick | `ReadGap` and `Foto.unread_projects` in `timbre/models.py`, `read_foto` in `timbre/lector.py`, `TRANSIENT_ITEM_LIMIT` in `timbre/ao.py`, `View.processed` in `timbre/plan.py`; `tests/test_tick_isolation.py::TestTickIsolation::test_a_vanished_worker_skips_only_its_project`, `tests/test_tick_isolation.py::TestTickIsolation::test_a_failed_session_get_skips_only_its_project`, `tests/test_tick_isolation.py::TestTickIsolation::test_three_transient_items_stop_the_tick_as_offline` |
| A known session whose item could not be read stays known, so reading it again is not a new worker | `Baseline.advance` in `timbre/ledger.py` keeps the ids of unreadable items and of unread projects; `tests/test_baseline.py::TestTheNewWorkerEdge::test_an_unreadable_last_foto_no_longer_loses_a_new_workers_f9`, `tests/test_tick_isolation.py::TestTickIsolation::test_a_failed_session_get_skips_only_its_project` |
| The detector compares the real Foto against a typed baseline; no fabricated "previous photo" reaches it | `detect` in `timbre/detector.py` and `Baseline` in `timbre/ledger.py`; `tests/test_baseline.py::TestTheNewWorkerEdge::test_the_detector_never_receives_an_altered_foto` |
| A `version: 1` state.json on disk is a cold start with one `remigrated_v1` warning per file fingerprint, never a `state_error`; the first real save writes version 2, a failed Telegram waits in the persistent queue and a broken contract on the same tick does not swallow the warning | `Ledger.load` in `timbre/ledger.py`, `remigrated_alert` in `timbre/decide.py`, `deliver_remigrated` in `timbre/outlets.py`; `tests/test_ledger_migration.py::TestTheV1StateOnDisk::test_a_v1_state_is_a_cold_start_with_one_remigrated_warning`, `tests/test_ledger_migration.py::TestTheV1StateOnDisk::test_a_failed_remigration_telegram_is_queued_and_retried`, `tests/test_ledger_migration.py::TestTheV1StateOnDisk::test_a_v1_state_still_sounds_when_the_same_tick_breaks_its_contract` |
| A sticky mark is the only memory of a nonstandard alert and `prune` never drops it, so a clock jump over 7 days cannot make David hear it again | `Marks.prune` in `timbre/marks.py`, `Ledger.nonstandard_notified` in `timbre/ledger.py`; `tests/test_ledger_migration.py::TestTheV1StateOnDisk::test_a_sticky_mark_survives_a_clock_jump_and_never_rewrites_the_v1_map` |
| No v1 compatibility code path remains: no module, import, symbol, attribute or literal of the old migration or its mirrors | `tests/test_architecture_boundaries.py::TestNoV1CodePathsRemain::test_no_v1_code_paths_remain` |
| The tick lock is the OS lock `OsLock` on `timbre.tick.lock`: a live holder makes `run_tick` busy, the system drops a dead holder's lock within seconds, a reused PID in the old `timbre.lock` cannot block the tick, and a lock that cannot be opened raises instead of returning `busy` | `OsLock` and `StateDir.lock` in `timbre/store.py`, taken by `_RealMode.lock`, `silence_project` and `unsilence_project` in `timbre/tick.py`; `tests/test_store.py::TestOsLock` |
| `silence rm` persists `state.json` before `silence.json`: a failure between the two writes leaves the project silenced with a clean streak, never re-activating it on a stale count, and the v1 `remigrated_v1` event is emitted only after the state is on disk | `unsilence_project` and `UnsilenceResult` in `timbre/tick.py`, `_silence_rm` in `timbre/cli.py`; `tests/test_timbre_dispatch_silence.py::TestDispatchFlows::test_a_failed_second_write_leaves_the_project_silenced_with_a_clean_streak`, `tests/test_ledger_migration.py::TestTheV1StateOnDisk::test_a_failed_ledger_write_on_a_v1_state_leaves_no_phantom_event` |
| State writes go through `atomic_write_json`/`atomic_write_text`, and `os.replace`/`open(..., "w")` live only in `timbre/store.py` | `atomic_write_json` and `atomic_write_text` in `timbre/store.py`, `_save_repo_cache` in `timbre/lector.py`; `tests/test_architecture_boundaries.py::TestStateWritesHaveOneHome` |
| The CI edge a hold keeps is the edge of a fact a filter held, or of one this tick's delivery did not mark delivered, read once by `Plan.kept_ci`; a silence, a quota, a busy coordinator, a send error and an escalation all keep it the same way, so the F2b sounds once the hold is gone while its head and CI state stay the same | `Plan.kept_ci` and `Plan.held_ci_events` in `timbre/decide.py`, `held_events` in `timbre/delivery.py`, `kept_ci=plan.kept_ci(...)` in `timbre/tick.py`; `tests/test_kinds.py::TestAnUndeliveredF2bSoundsAgain`, `tests/test_tick.py::TestAF2bSurvivesASilence::test_a_ci_done_during_silence_sounds_after_silence_rm`, `tests/test_tick.py::TestAF2bSurvivesASilence::test_a_ci_done_in_the_escalation_tick_sounds_after_silence_rm` |
| `--only-project` is read in one place: every later decision asks `View` | `View.of` in `timbre/plan.py`; `tests/test_architecture_boundaries.py::TestOnlyProjectsIsReadInOnePlace` (lint AST: no other module of the package reads the attribute) |
| A held fact keeps its reason, and the reason is its event; a queued Telegram is retried in the phase its kind belongs to | `retain` and `Held` in `timbre/decide.py`, `AlertPhase` in `timbre/models.py`, `_phase_of` and `AlertQueue.due` in `timbre/ledger.py`, `retry_alerts` in `timbre/outlets.py`; `tests/test_tick.py::TestTheThreeAlertPhases`, `tests/test_tick.py::TestTheThreeAlertPhases::test_failed_quota_notice_and_due_probe_wait_for_a_live_coordinator` |
| Every `events.jsonl` line is built by `Telemetry.emit`, with the name and fields production already stored | `Telemetry` in `timbre/store.py`; `tests/test_telemetry.py::TestTelemetry` |
| A broken contract sounds once per machine, AO version and command template (no ids); a global command keeps the key it always had | `drift` in `timbre/keys.py`, `plan_gaps` in `timbre/decide.py`, `_Delivery.gaps` in `timbre/delivery.py`; `tests/test_tick_isolation.py::TestTickIsolation::test_drift_alert_sounds_once_per_template_not_per_session`, `tests/test_tick_isolation.py::TestDriftKeys::test_a_global_drift_keeps_the_key_it_always_had` |
| A project left unread for `UNREADABLE_ALERT_SECONDS` (10 min) or more, for any reason, broken contract included, sounds one Telegram per episode; the episode ends on the first tick that reads it whole | `unreadable_since` in `Ledger` (`timbre/ledger.py`), `plan_unreadable` in `timbre/decide.py`, `_Delivery.unreadable` in `timbre/delivery.py`, `unreadable` in `timbre/keys.py`; `tests/test_tick_isolation.py::TestTickIsolation::test_a_project_blind_for_10_minutes_sounds_once_per_episode`, `tests/test_tick_isolation.py::TestTickIsolation::test_a_second_project_in_an_already_reported_drift_still_sounds_unreadable` |
| Model `Literal` types and `VALID_*` sets share one source of truth | `typing.get_args` in `timbre/models.py`; `tests/test_lector.py::TestReviewStatusAndEnumResilience::test_valid_sets_match_literal_types` |
| A deploy has no time-based waits (each machine is checked, then the next) and a coordinator never asks David to run a step by hand: on Gon-PC the elevated steps go through `ssh pc` | the coordinator applies it: `rules/orchestrator.md` §Despliegues, synced by `timbre rules sync`; `tests/test_rules.py::TestLoadRulesBundle::test_loads_real_versioned_rules_with_required_directives` fails if the section is lost |
| A background command carries a timeout and cannot read stdin | the worker applies it: `rules/worker.md` §Comandos en segundo plano, synced into the project by `timbre rules sync`. Timbre cannot look inside a shell, so `F6`/`F7` only report the silence or the cut that a command ignoring the rule leaves behind |
| A worker keeps its temporaries in `.tmp-ao/` inside its worktree and never runs `rm -rf` on a variable or outside it, because Claude Code asks for confirmation even in `bypass-permissions` | the worker applies it: `rules/worker.md` §Temporales y borrados, synced by `timbre rules sync`; `tests/test_rules.py::TestLoadRulesBundle::test_loads_real_versioned_rules_with_required_directives` fails if the section is lost |
| One fact sounds once per episode | `Marks` in `timbre/ledger.py` + `client_message_id` in `timbre/keys.py` (re-exported as `fact_client_message_id`); `test_hung_turn_wakes_the_coordinator_once_with_the_real_fixture` |
| Every `fact_key` is built by one function of `timbre/keys.py`, and each format stays byte for byte what production already stored. Only `rules:` (the rules-sync notice) is still built in place | `timbre/keys.py`; `tests/test_architecture.py::TestEveryKeyComesFromKeys` (no f-string with a key prefix in `timbre/decide.py`, `timbre/delivery.py`, `timbre/tick.py`, `timbre/detector.py` or `timbre/rules.py`, with `KEY_EXCEPTIONS`), `tests/test_keys.py::TestEveryKeyFormat` (a literal per function, from `tests/fixtures/state/`), `tests/test_keys.py::TestTheProductionKeysRebuild` (every current key of the three states rebuilds) |
| What is decided per fact kind lives in one row of `KINDS`: destinations, the memory it is measured against, streak, F8 coverage and absorption, grouping, quota bypass and alert phase | `KINDS` and `KindSpec` in `timbre/models.py`, read by `_fact` in `timbre/detector.py` and by `Notice.counts_toward_streak`, `_coalesce_hechos`, `ci_edge` in `timbre/decide.py`; `tests/test_kinds.py::TestEveryRowAsMeasured`, `tests/test_kinds.py::TestTheCodeReadsTheTable`, `tests/test_architecture.py::TestOneSourcePerKind` |
| The detector thresholds 120, 600 and 900 live only in `DetectorConfig` | `DetectorConfig` in `timbre/models.py`; `tests/test_architecture.py::TestThresholdsHaveOneSource::test_thresholds_have_one_source` |
| No code or test file exceeds 1000 lines | `tests/test_architecture.py::TestNoCodeFileExceeds1000Lines::test_no_code_file_exceeds_1000_lines`, `tests/test_structure.py::TestFileSizes::test_no_file_grows_past_its_limit` |
| The detector is one function per rule over a project computed once; F6/F7 mark a worker before F1 looks at it | `_RULES`, `_Project` and `_fact` in `timbre/detector.py`; `tests/test_detector_turns.py::TestHungTurnAndCutTurn::test_a_cut_worker_that_f1_would_wake_gets_only_the_cut` |
| A CI fact (F2a, F2b, F3a, F3b) names its PR in `Hecho.pr_number`; nobody parses it back out of the key | `Hecho.pr_number` in `timbre/models.py`, `ci_edge` in `timbre/decide.py`; `tests/test_detector_reports.py::TestTheCiFactsCarryTheirPr::test_ci_facts_carry_their_pr_number` |
| The notice prefix and the message cap have one source, and a summary trims only its flexible part | `NOTICE_PREFIX`, `MAX_NOTICE_LEN`, `notice_head` and `fit_body` in `timbre/models.py`; `tests/test_architecture.py::TestOneSourcePerNoticeFact` |
| A project escalates at most once per tick; the notices left behind wait like any silenced fact, in the real tick and in its rehearsal | `_Delivery.escalated` and the silences the tick opens with, checked at the top of the notice loop in `timbre/delivery.py`; `tests/test_timbre_dispatch.py::TestDispatchFlows::test_one_escalation_per_project_per_tick`, `tests/test_dry_matches_real.py::TestTheTickAndItsRehearsalDecideTheSame`, `tests/test_cli.py::TestDetectReproducesAnEscalation` |
| `run_tick` fits on a screen: one short sequence of named steps | `run_tick` and `TickEnv` in `timbre/tick.py`; `tests/test_architecture_boundaries.py::TestRunTickFitsOnAScreen` |
| The tick and its `detect --state-dir` rehearsal run one sequence, `TickEnv.run`, so neither decides or executes on its own | `TickEnv.run` and `run_tick` in `timbre/tick.py`, `_emit_plan` in `timbre/cli.py`; `tests/test_architecture_boundaries.py::TestOnlyTickEnvRunsATick`, `tests/test_cli.py::TestBothCommandsRunTheSameTick` |
| `dry_run` is decided in one place: `TickEnv` picks the outlet and the lock, everyone else asks the outlet | `TickConfig` and `TickEnv` in `timbre/tick.py`; `tests/test_architecture_boundaries.py::TestDryRunIsDecidedInOnePlace` |
| The plan carries one typed action per notice and nobody asks whether the tick rehearses: `delivery` dispatches the five actions with `match`, and each outlet owns the real-vs-rehearsal behaviour | `NoticeAction` and the five actions in `timbre/plan.py`, `decide` in `timbre/decide.py`, `execute` and `notices` in `timbre/delivery.py`, `RealOutlet` and `DryOutlet` in `timbre/outlets.py`; `tests/test_architecture_plan.py::TestNoRehearsalFlagOutsideTheOutlet`, `tests/test_architecture_plan.py::TestDeliveryDispatchesTypedActions`, `tests/test_architecture_plan.py::TestNoticeTypesAreExplicit` |
| The send capability is declared once, and only the outlet and the rules sync use it | `AoClient.send` in `timbre/ao.py`, `RealOutlet` in `timbre/outlets.py`; `tests/test_architecture_boundaries.py::TestOnlyTheOutletSends` |
| `timbre detect --state-dir` shows the same plan a dry-run tick would deliver, without writing | `decide` in `timbre/decide.py`, `_emit_plan` in `timbre/cli.py` over the same `TickEnv` (la fase temprana y una lectura que para el tick incluidas); `tests/test_cli.py::TestDetectReproducesTheDryRunTick` (mismas acciones, claves y cids, con la cuota, `TestDetectReproducesTheQuotaNotice`, el coordinador ocupado, `TestDetectReproducesABusyCoordinator`, la escalada, `TestDetectReproducesAnEscalation`, el contrato roto, `TestDetectReproducesAContractStop`, y la fase temprana y AO caído, `TestDetectReproducesTheEarlyPhase`) |
| The preview of a stored state writes nothing: no state, no repository cache, and no AO read for a saved Foto | `TickEnv.read` and `TickEnv.load` in `timbre/tick.py`, `_emit_plan` in `timbre/cli.py`; `tests/test_cli.py::TestDetectReproducesTheDryRunTick::test_the_preview_never_writes_the_repository_cache`, `tests/test_cli.py::TestDetectReproducesTheDryRunTick::test_a_stored_foto_never_reads_ao` |
| A new provider wait and the attention reset it starts land as one write, so a tick cut before that phase resets on restart and never silences on a stale count | `quota` in `timbre/delivery.py`; `tests/test_quota_notices.py::TestTheQuotaResetLandsWithItsBook` |
| The provider entry notice of a silenced project is suppressed by `decide`, and its acknowledgement is kept, so the real tick and the rehearsal both stay quiet and the wait is not left pending | `QuotaNotice` in `timbre/plan.py`, `quota_notices` in `timbre/decide.py`, `_Delivery.quota` in `timbre/delivery.py`; `tests/test_dry_matches_real.py::TestASilencedProjectWaitsTheSameInBothModes` |
| A delivered or discarded Telegram leaves the queue at once, so a tick cut between two alerts never repeats the first | `retry_alerts` in `timbre/outlets.py`; `tests/test_tick.py::TestEveryRetriedAlertLeavesTheQueueAtOnce` |
| A quota incident keeps one wait and one Telegram until a healthy turn. Visible quota failures and healthy turns are ordered by completion time, and a new incident takes over in the same tick. A tick cut between two entry notices sends the missing one exactly once. | `step` + `after_probes` + `ack_notice` in `timbre/quota.py`; `tests/test_timbre_reports.py::TestQuotaIncidentTransitions` and `TestQuotaWakeAndReplay`, `tests/test_quota_notices.py::TestTwoEntryNoticesAcrossACrash` |
| A provider wait is frozen and its seen turns are a tuple, so `step`, `after_probes` and `ack_notice` return new waits and never write through the book they received, while `state.json` still stores `seen_turn_ids` as a list | `QuotaWait` in `timbre/quota.py`; `tests/test_quota.py::TestTheQuotaWaitIsImmutable`, `tests/test_quota.py::TestTheMachineNeverMutatesItsInput`, `tests/test_timbre_quota.py::TestTheWaitASavedTickReadsBack`, `tests/test_timbre_balance.py::TestBalanceIsNotQuota` |
| A missing balance is not a quota: the kind comes from the error text, never from the `provider.quota` label | `classify_provider_stop` in `timbre/quota.py`; `tests/test_quota.py::TestProviderStopKinds`, `tests/test_timbre_balance.py::TestBalanceIsNotQuota` |
| A balance notice asks for a top-up and never names an hour; its wait touches the coordinator every 30 minutes, and a quota hour or an unrecognised stop every 15 | `entry_text` in `timbre/texts.py`, `probe_interval`, `next_check_after_probe` in `timbre/quota.py`; `TestBalanceIsNotQuota::test_the_real_1745_balance_waits_with_one_notice_touches_every_30_min_and_closes_healthy` |
| A later failure that knows less never downgrades a wait or reschedules its cadence | `supersedes` in `timbre/quota.py`; `TestProviderStopKinds::test_a_later_kind_never_downgrades_the_wait`, `TestQuotaWakeAndReplay::test_a_retry_without_an_hour_keeps_the_probe_cadence` |
| A balance notice names only the account the error text named; the project default is offered as context, never as the account that failed | `AoClient.default_provider` (reads `ao project get --json`, models only) in `timbre/ao.py`; `tests/test_timbre_balance.py::TestBalanceIsNotQuota::test_a_bare_402_names_the_project_default_without_claiming_it_failed` and `..._test_a_session_on_another_model_never_gets_its_account_confused_with_the_default` |
| Each tick records the commit it ran, read from its own checkout | `code_commit` in `timbre/source.py`, `TickReport.code_commit`; `tests/test_source.py`, `TestStateAndCli::test_the_tick_records_the_commit_it_ran` |
| A quota hour is read from the whole error, never a truncated one | `TURN_TRANSCRIPT_CAP`, `TURN_TRANSCRIPT_FULL_CAP`, `_quota_error_lost_its_middle` in `timbre/lector.py`; `test_a_truncated_quota_error_is_read_again_without_cap` |
| F6 never claims silence it could not see | `progress_covers_turn` in `timbre/lector.py` and `unknown_progress` in `timbre/detector.py`; `tests/test_timbre_reports.py::TestTheFalseSilenceOf20261124` |
| The transcript window is parsed once at the AO frontier into typed entries: entry dates come only from `_entry_at`, and `lector.py` never copies transcript fields one by one | `_parse_window`, `TranscriptWindow`, `TranscriptEntry` and `_read_transcript` in `timbre/transcripts.py`; `tests/test_architecture_boundaries.py::TestTranscriptWindowHasOneFrontier`; `tests/test_lector_transcript_window.py::TestTranscriptWindow` |
| A report AO never delivered is news even when no turn moved | `F8_worker_report` in `timbre/detector.py`; `tests/test_timbre_reports.py::TestTheReportThatNeverWokeAnyone`, `tests/test_detector_reports.py::TestTheReportTheCoordinatorNeverSaw` |
| The pending reports of a tick are indexed once per project, and F8, F10 and F11 read that index instead of scanning `Foto.pending_reports` again | `_reports_by_project` and `_Project.reports_by_session` in `timbre/detector.py`; `tests/test_detector_reports.py::TestReportsBySessionIsBuiltOnce` |
| The projects whose open PRs are unreadable this tick are decided once by `Foto.pr_unreadable_projects()`, and `View`, the detector and `Baseline` ask it | `Foto.pr_unreadable_projects` in `timbre/models.py`, `View.of` in `timbre/plan.py`, `detect` in `timbre/detector.py`, `Baseline.advance`/`from_foto` in `timbre/baseline.py`; `tests/test_architecture_boundaries.py::TestPrUnreadabilityHasOneSource`, `tests/test_baseline.py::TestTheUnreadablePrPolicyHasOneSource` |
| A live idle worker whose last turn ended without its own reply (failed, or finished with no assistant message after what it was asked) wakes the coordinator once, however active the coordinator was afterwards, unless it wrote its own report (after the request when the turn completed, after the turn ended when it failed) or its stored reports could not be read; the notice answers the worker's F1 and never replaces the worker's F8 | `F10_worker_dead`, `_dead_turn` and the pending-report check in `timbre/detector.py`, `_turn_reply`/`last_turn_asked_at` in `timbre/transcripts.py`, `SessionSnapshot.last_turn_reply`/`last_turn_asked_at` and `covers_idle` in `timbre/models.py`; `tests/test_timbre_dead_turn.py::TestTheDeadWorkerOf20261205::test_the_worker_that_died_without_a_reply_wakes_the_coordinator_in_minutes`, `tests/test_timbre_dead_turn.py::TestTheDeadWorkerOf20261205::test_a_completed_turn_without_a_reply_and_a_later_report_delivers_the_f8_not_f10`, `tests/test_timbre_dead_turn.py::TestTheDeadWorkerOf20261205::test_a_failed_turn_with_a_report_before_it_ended_wakes_the_coordinator_once`, `tests/test_detector_dead_turn.py::TestDeadTurn::test_a_failed_turn_that_answered_is_not_dead` |
| A project whose live coordinator declared explicit closure (`CIERRE_ENCARGO:`) with readable PRs and reports, zero owned open PRs and no later worker activity or report stops emitting F5 and sends one sticky Telegram to David per closure episode; placeholder template echoes are ignored, and any new worker, PR, worker move/report or `REAPERTURA_ENCARGO:` reopens it | `ClosureSignal`, `F11_project_closed` and `KindSpec.sticky` in `timbre/models.py`, `_parse_closure` in `timbre/transcripts.py`, `_project_closure` and `_f11` in `timbre/detector.py`, `f11` in `timbre/keys.py`, `f11_summary` in `timbre/texts.py`; `tests/test_timbre_closure.py::TestTheClosedProjectOf20261206::test_a_declared_closure_stops_f5_and_sends_one_sticky_telegram`, `tests/test_timbre_closure.py::TestTheClosedProjectOf20261206::test_new_work_reopens_and_a_second_closure_sends_a_second_telegram`, `tests/test_detector_closure.py::TestProjectClosure::test_unreadable_reports_or_prs_keep_the_project_open`, `tests/test_lector_closure.py::TestClosureReading::test_template_echo_placeholder_summary_is_ignored` |
| `gh pr list` asks for `GH_PR_LIST_LIMIT` PRs, and a response that reaches it is a repo read failure, never "the rest closed" | `GH_PR_LIST_LIMIT` in `timbre/guard.py`, `GhClient.open_prs` in `timbre/ao.py`, `parse_gh_prs` in `timbre/prs.py`; `tests/test_lector.py::TestTheGhPrListLimit` |
| Reading AO's stored reports is read-only and never stops the tick | `_read_pending_reports` (`mode=ro`, errors into `Foto.reports_error`) in `timbre/reports.py`; `tests/test_lector_reports.py::TestThePendingReportsRead` |
| One classification of AO failures: every caller (`read_foto`, `rules check`, `rules sync`) reads AO through `AoClient`; a timeout, 429/5xx or a locked database is TRANSIENT, never a broken contract, and a 401/403 on a global read is AO down | `classify`, `as_stop` and `AoClient` in `timbre/ao.py`; `tests/test_ao_client.py::TestOneClassification`, `tests/test_rules.py::TestCheckAndSyncProjectRules::test_a_set_config_timeout_is_offline_not_contract` |
| Only `ao send` to a live orchestrator of the project | `ActionGuard` in `timbre/guard.py`; `tests/test_guard.py` |
| The synced rules live in `rules/` and reach a project only through `timbre rules sync` | `timbre/rules.py`; `tests/test_rules.py` |
| Alerts are plain Spanish with machine, project and session; telemetry times in UTC. The coordinator's F2a, F2b, F3a and F3b summaries too, with the action it can take | `timbre/texts.py`, text assertions in `tests/test_timbre.py`; `tests/test_detector_reports.py::TestTheCoordinatorReadsSpanish::test_coordinator_summaries_are_spanish` |
| A summary's text never moves a key or a client_message_id: F2a, F3a and F3b go alone, and an F2b keeps the length that decides where its worker's F1 notice splits | `groups_with` in `KINDS`, `_CI_DONE` in `timbre/texts.py`; `tests/test_detector_reports.py::TestTheCoordinatorReadsSpanish::test_an_f1_with_its_f2b_splits_where_the_english_notice_did`, `tests/test_timbre_ci_notices.py::TestDispatchFlows::test_f1_with_three_ci_done_keeps_its_keys_and_cids_under_the_cap` |
| A refactor keeps the outward behaviour of c46fabe: sends, recovers, Telegrams, silences and the meaning of the state, seed by seed | `tests/test_replay_golden.py::TestReplayGolden` over `tests/replay/golden/`; a change on purpose is a seed with `expected_diff` (`B4`, `textos`, `F2b-silencio`, `dry_run_after_wake`, `B4-dry`, `cuota-dry`, `saldo-gana`) proven by `declared_difference` in `tools/replay_diff.py`, with the confirmed wake, the F2b edges each tree kept and the destination of every replacement as evidence (`tests/replay/harness.py`), never a mask; `tests/test_replay_proofs.py::TestOnlyProvenTextsAreDeclared`, `tests/test_replay_proofs.py::TestOnlyAProvenDryRunAfterWakeIsDeclared`, `tests/test_replay_proofs.py::TestOnlyAProvenF2bAfterASilenceIsDeclared`, `tests/test_replay_proofs.py::TestOnlyAProvenRehearsalDifferenceIsDeclared`, `tests/test_replay_proofs.py::TestOnlyAProvenBalancePriorityIsDeclared` |
| No secrets, tokens or client names in code, commits, fixtures or reports | `is_neutral` in `tools/redact_state.py`, `tests/test_fixtures_neutral.py`; review |

Tests call the public entry points (`read_foto`, `detect`, `run_tick`) and assert
literal expected values. A test that still passes when a function returns `None`
does not count as coverage.
