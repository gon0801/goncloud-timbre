# Goncloud Timbre Interrogate Fixes Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Fix all 18 verified defects found by the `/interrogate` review of `goncloud-timbre` (`cd72b20`) across the command guard, persistence layer, reader/detector, rules sync, dispatcher, and Windows/macOS CLI entrypoints.

**Architecture:** Group the 18 fixes into 6 independent, bottom-up tasks aligned by module ownership (`guard.py` -> `state.py` -> `models.py`/`lector.py`/`detector.py` -> `rules.py` -> `dispatch.py`/`cli.py` -> `run_tick.py`/`autostart.py`/`cli.py`). Each task preserves zero third-party dependencies, follows strict TDD with deterministic fake runners and temporary directories, and ends with a green full-suite run and an atomic commit.

**Tech Stack:** Python 3.12+ standard library only (`unittest`, `dataclasses`, `json`, `os`, `ntpath`, `plistlib`, `io`, `uuid`, `traceback`), Agent Orchestrator CLI v0.15.3+, GitHub CLI (`gh`).

**Spec:** Hallazgos verificados 1 al 18 del reporte `/interrogate` sobre `goncloud-timbre` en `cd72b20` y contrato original de Partes 1 a 4 + Pedidos 06 y 07 (`PLANO.md` v1.2 en `mini:/Users/gon/.openclaw/workspace-plano/proyectos/motor-encargos/PLANO.md`).

## Global Constraints

- Python 3.12+ standard library only; zero third-party packages added to `pyproject.toml`.
- `timbre/guard.py` remains the ONLY module in `timbre/` permitted to import or invoke `subprocess` (verified by `tests/test_guard.py` AST audit).
- Never invoke real `ao`, `gh`, `ssh`, `launchctl`, `schtasks`, or Telegram during unit tests; use deterministic fake runners and `tempfile.TemporaryDirectory()`.
- Never edit `PLANO.md`, `pedidos/*`, `goncloud` server files, or `~/.ao/remotes.json`.
- Preserve compatibility with macOS (`darwin`) and Windows (`win32`), including 7-digit fractional timestamps, CRLF outputs, and `pythonw.exe` without console streams.
- All existing 74 unit tests must remain passing alongside every new regression test (`python3 -m unittest discover -s tests -v`).

## Review Focus

1. Quoted Windows paths containing spaces in `schtasks /Create /TR` (for example `C:\Program Files\Python314\pythonw.exe`) must pass `guard.validate_command(..., scope="autostart")`, while any shell metacharacter (`&`, `|`, `;`, `>`, `<`, newline) inside or outside quotes must raise `LockViolationError` (pinned in Task 1).
2. A stale `timbre.lock.reclaim` file left behind by a hard-killed process during lock recovery must be reclaimed after its short stale timeout instead of wedging `PidLock.acquire()` permanently (pinned in Task 2).
3. Reversed (`END` before `BEGIN`) or duplicated Timbre markers in AO rules must fail closed with `ValueError` under `replace_all=False` so existing project instructions are never truncated, while `replace_all=True` still permits explicit recovery (pinned in Task 4).
4. Partial `gh` failures (one repo succeeds and another times out in the same tick) must update `last_foto.json` for the healthy repo while keeping the previous `open_prs` snapshot for the failed repo so `F2_ci_done` is preserved (pinned in Task 5).
5. Running `timbre silence rm <project>` when `silence.json` exists but `state.json` does not exist yet must still unsilence cleanly with exit code 0 and without creating an empty `state.json` (pinned in Task 5).

---

## File Structure

- Modify `timbre/guard.py`: pin `autostart` allowlist targets (`ai.goncloud.timbre`, `GoncloudTimbre`), parse Windows `/TR` command strings strictly, and expose `is_valid_github_repo` for cache validation.
- Modify `timbre/state.py`: add `StateCorruptionError`, fail closed on corrupt `state.json`/`silence.json`, and make `PidLock` stale recovery and ownership verification atomic.
- Modify `timbre/models.py`: add `"unknown"` to `CiState` and `VALID_CI_STATES`.
- Modify `timbre/lector.py`: classify `ao status --json` drift as `CliContractError`, validate AO IDs and cached repos before `run_guarded`, deduplicate GitHub repos case-insensitively, attribute unowned shared-repo PRs to active-worker or crashed-orchestrator projects, and map unknown/stale CI checks to `"unknown"`.
- Modify `timbre/detector.py`: require `review.target_sha == pr.head_sha` for `F3_review_cancelled` and `F3_review_stalled`.
- Modify `timbre/rules.py`: classify `ao status --json` drift as `CliContractError`, normalize CRLF line endings, and fail closed on malformed or duplicated markers in `merge_managed_block`.
- Modify `timbre/dispatch.py`: fix single-tick `unanswered_streak` escalation, enforce `orch.activity == "idle"` and `rate_cap_per_hour` before `--recover-only`, break `pending_send` infinite `recover_error` deadlocks, isolate `--only-project` side effects and `last_foto.json` merging, preserve `F2_ci_done` across deferrals and `gh` errors, handle `StateCorruptionError` fail-closed, and avoid `repo_cache.json` writes under `--dry-run`.
- Modify `timbre/autostart.py`: export `resolve_windows_pyw` for shared use by `render` and `install`.
- Modify `timbre/cli.py`: reset `unanswered_streak` on `silence rm`, align `autostart render` with `install` and host/cross-OS path handling, return exit code `5` on `state_error`, and guard stdout against narrow encodings (`cp1252`/`cp437`/`ascii`).
- Modify `run_tick.py`: write `task.stdout.log` only when output is non-empty (keeping `daemon_offline` silent) and flush uncaught tracebacks to `task.stderr.log` before closing streams.
- Test `tests/test_guard.py`, `tests/test_lector.py`, `tests/test_detector.py`, `tests/test_rules.py`, `tests/test_timbre.py`.

---

### Task 1: Tighten `autostart` Allowlist and Export Repo Validator (`timbre/guard.py`)

Covers verified Finding #3 and Review Focus #1.

**Files:**
- Modify: `timbre/guard.py:33-39,207-216,347-386`
- Test: `tests/test_guard.py`

**Interfaces:**
- Consumes: none.
- Produces:
  - `ALLOWED_LAUNCHD_LABELS: frozenset[str] = frozenset({"ai.goncloud.timbre"})`
  - `ALLOWED_WINDOWS_TASKS: frozenset[str] = frozenset({"GoncloudTimbre"})`
  - `is_valid_github_repo(value: str) -> bool` (public alias/rename of `_is_valid_github_repo`, consumed by Task 3 `timbre/lector.py`)
  - `_parse_windows_tr(tr_value: str) -> list[str] | None` and `_is_valid_schtasks_tr(tr_value: str) -> bool`

- [ ] **Step 1: Write the failing tests in `tests/test_guard.py`**

Add tests in `tests/test_guard.py`:
- `test_autostart_rejects_schtasks_tr_injection_and_non_timbre_targets`: assert `LockViolationError` for:
  - `["schtasks", "/Create", "/F", "/SC", "MINUTE", "/MO", "1", "/RL", "LIMITED", "/TN", "GoncloudTimbre", "/TR", 'powershell.exe -NoP -Command calc.exe # run_tick.py']`
  - `["schtasks", "/Create", "/F", "/SC", "MINUTE", "/MO", "1", "/RL", "LIMITED", "/TN", "GoncloudTimbre", "/TR", 'cmd.exe /c "whoami" & rem run_tick.py']`
  - `["schtasks", "/Create", "/F", "/SC", "MINUTE", "/MO", "1", "/RL", "LIMITED", "/TN", "OtherTask", "/TR", '"pyw.exe" "C:\\dev\\goncloud-timbre\\run_tick.py"']`
  - `["schtasks", "/Create", "/F", "/SC", "MINUTE", "/MO", "1", "/RL", "LIMITED", "/TN", "GoncloudTimbre", "/TR", '"pythonw.exe" "C:\\dev\\run_tick.py" --state-dir "C:\\tmp\\s" --extra']`
  - `["schtasks", "/Delete", "/F", "/TN", r"\Microsoft\Windows\Defender\ScheduledScan"]`
  - `["launchctl", "bootout", "gui/501/com.apple.Finder"]`
  - `["launchctl", "bootstrap", "gui/501", "/tmp/attacker.plist"]`
  - `["launchctl", "bootstrap", "gui/501", "/Users/dn/Library/LaunchAgents/../evil/ai.goncloud.timbre.plist"]`
- `test_autostart_accepts_quoted_windows_paths_with_spaces`: assert `validate_command(..., scope="autostart")` passes for `/TR` equal to `'"C:\\Program Files\\Python314\\pythonw.exe" "C:\\Users\\David N\\dev\\goncloud-timbre\\run_tick.py" --state-dir "C:\\Users\\David N\\AppData\\Local\\timbre"'`, and rejects the same string with `& calc.exe` inside or outside quotes.

- [ ] **Step 2: Run the new tests to verify they fail**

Run: `python3 -m unittest tests.test_guard -v`
Expected: FAIL on `test_autostart_rejects_schtasks_tr_injection_and_non_timbre_targets` because `validate_command` currently accepts the injected `/TR` and arbitrary targets.

- [ ] **Step 3: Implement strict `autostart` validation and `is_valid_github_repo` in `timbre/guard.py`**

In `timbre/guard.py`:
- Add `ALLOWED_LAUNCHD_LABELS: frozenset[str] = frozenset({"ai.goncloud.timbre"})` and `ALLOWED_WINDOWS_TASKS: frozenset[str] = frozenset({"GoncloudTimbre"})`.
- Add `_ALLOWED_PYTHON_BINS: frozenset[str] = frozenset({"pyw", "pythonw", "python", "python3"})` and `_FORBIDDEN_TR_CHARS = frozenset('&|;><`\r\n')`.
- Rename `_is_valid_github_repo` to `is_valid_github_repo(value: str) -> bool` (and update its internal call in `_validate_read`).
- Implement `_parse_windows_tr(tr_value: str) -> list[str] | None`:
  - Reject empty string or any character in `_FORBIDDEN_TR_CHARS`.
  - Tokenize respecting double-quoted segments (do not treat backslashes as POSIX escapes so `C:\dev\run_tick.py` stays intact); return `None` on unclosed quote.
- Implement `_is_valid_schtasks_tr(tr_value: str) -> bool`:
  - Parse via `_parse_windows_tr(tr_value)`.
  - Require `len(tokens) in (2, 4)`.
  - Require `_normalize_binary(tokens[0]) in _ALLOWED_PYTHON_BINS`.
  - Require `ntpath.basename(tokens[1]).lower() == "run_tick.py"`.
  - If `len(tokens) == 4`, require `tokens[2] == "--state-dir"` and `_is_non_empty_not_flag(tokens[3])`.
- Update `_validate_autostart(bin_name: str, args: list[str]) -> None`:
  - `launchctl bootout`: require `len(args) == 2`, `_LAUNCHCTL_BOOTOUT_RE.fullmatch(args[1])`, and `args[1].rsplit("/", 1)[1] in ALLOWED_LAUNCHD_LABELS`.
  - `launchctl bootstrap`: require `len(args) == 3`, `_LAUNCHCTL_BOOTSTRAP_DOMAIN_RE.fullmatch(args[1])`, `args[2]` starts with `"/"`, has no `".."` path segment (`".." not in args[2].split("/")`), has no control characters (`\r`, `\n`), and ends with `f"/Library/LaunchAgents/{label}.plist"` for `label in ALLOWED_LAUNCHD_LABELS`.
  - `schtasks /Create`: require `args[9] in ALLOWED_WINDOWS_TASKS` and `_is_valid_schtasks_tr(args[11])`.
  - `schtasks /Delete`: require `args[3] in ALLOWED_WINDOWS_TASKS`.

- [ ] **Step 4: Run tests to verify pass**

Run: `python3 -m unittest discover -s tests -v`
Expected: PASS (all existing + new guard tests pass, including AST subprocess audit).

- [ ] **Step 5: Commit**

```bash
git add timbre/guard.py tests/test_guard.py
git commit -m "fix(guard): pin autostart targets and parse schtasks /TR strictly"
```

---

### Task 2: Fail-Closed State Loading and Atomic `PidLock` (`timbre/state.py`)

Covers verified Findings #10 (storage layer), #13, and Review Focus #2.

**Files:**
- Modify: `timbre/state.py:109-202,283-294,354-365`
- Test: `tests/test_timbre.py`

**Interfaces:**
- Consumes: none.
- Produces:
  - `class StateCorruptionError(RuntimeError)` with attributes `path: Path` and `detail: str` (consumed by Task 5 `timbre/dispatch.py` and `timbre/cli.py`).
  - `TimbreState.load(path: Path) -> TimbreState` (raises `StateCorruptionError` if `path` exists and is unreadable, malformed JSON, or non-mapping).
  - `SilenceStore.load(path: Path) -> SilenceStore` (raises `StateCorruptionError` if `path` exists and is unreadable, malformed JSON, or non-mapping).
  - `PidLock(path: Path, *, stale_seconds: float = DEFAULT_LOCK_STALE_SECONDS, reclaim_stale_seconds: float = 10.0, is_pid_alive: Callable[[int], bool | None] | None = None)` with atomic stale recovery and ownership-checked `release()`.

- [ ] **Step 1: Write the failing tests in `tests/test_timbre.py`**

Add tests in `tests/test_timbre.py`:
- `test_corrupt_state_and_silence_files_raise_state_corruption_error`:
  - Write truncated JSON `{truncated` to `state.json` and assert `TimbreState.load(state_path)` raises `StateCorruptionError` with `.path == state_path`.
  - Write trailing-comma JSON `{"version": 1, "entries": {"proj-a": {"reason": "manual",}}}` and JSON array `[]` to `silence.json`; assert `SilenceStore.load(silence_path)` raises `StateCorruptionError`.
  - Assert missing files still return empty `TimbreState()` and `SilenceStore()`.
- `test_pidlock_concurrent_stale_recovery_grants_exactly_one_owner`:
  - Seed `timbre.lock` with `"99999999\n"`.
  - Spawn 2 threads with `threading.Barrier(2)` synchronized inside `is_pid_alive` returning `False`.
  - Assert `sum([r1, r2]) == 1` (never 2 simultaneous owners).
- `test_pidlock_release_never_unlinks_foreign_lock`:
  - Acquire `owner1`, manually replace lock file with `"54321:foreign\n"`, call `owner1.release()`.
  - Assert lock file still exists with `"54321:foreign\n"`.
- `test_pidlock_recovers_stale_reclaim_mutex`:
  - Seed stale `timbre.lock` (`"99999999\n"`) AND an expired `timbre.lock.reclaim` file (mtime backdated beyond `reclaim_stale_seconds=0.1`).
  - Call `PidLock(lock_path, reclaim_stale_seconds=0.1, is_pid_alive=lambda _p: False).acquire()`.
  - Assert returns `True` and `timbre.lock.reclaim` is cleaned up afterward.

- [ ] **Step 2: Run the new tests to verify they fail**

Run: `python3 -m unittest tests.test_timbre -v`
Expected: FAIL (`StateCorruptionError` missing, `PidLock` grants 2 simultaneous owners and unlinks foreign lock).

- [ ] **Step 3: Implement `StateCorruptionError`, fail-closed `.load()`, and atomic `PidLock` in `timbre/state.py`**

In `timbre/state.py`:
- Define `class StateCorruptionError(RuntimeError)` storing `self.path = path` and `self.detail = detail`, calling `super().__init__(f"corrupt state file {path}: {detail}")`.
- In `TimbreState.load(cls, path: Path) -> TimbreState` and `SilenceStore.load(cls, path: Path) -> SilenceStore`:
  - If `not path.is_file()`, return `cls()`.
  - Read UTF-8 text and `json.loads(...)`; on `(OSError, json.JSONDecodeError)` raise `StateCorruptionError(path, str(exc))`.
  - If `not isinstance(payload, Mapping)`, raise `StateCorruptionError(path, f"expected JSON object, got {type(payload).__name__}")`.
- In `PidLock`:
  - Add `reclaim_stale_seconds: float = 10.0` parameter, `self._token: str = uuid.uuid4().hex`, `self._owner_payload: str = ""`.
  - Write `f"{os.getpid()}:{self._token}\n"` in `_try_create()` and record `self._owner_payload`.
  - Update `_existing_lock_is_stale()` to parse PID from `first_token.split(":", 1)[0]` so legacy `<pid>\n` and new `<pid>:<token>\n` formats both parse cleanly.
  - Implement `_acquire_reclaim_mutex() -> Path | None` using `O_CREAT | O_EXCL` on `self.path.with_name(f"{self.path.name}.reclaim")`; if it exists and its mtime age exceeds `self.reclaim_stale_seconds`, unlink it and retry `O_CREAT | O_EXCL` once.
  - In `acquire()`: if `_try_create()` fails, acquire the reclaim mutex (if busy, return `False` immediately, non-blocking); inside `try ... finally` (always unlinking the reclaim mutex), re-check `_existing_lock_is_stale()`; only if still stale, unlink `self.path` and call `_try_create()`.
  - In `release()`: before unlinking `self.path`, read current file content; unlink ONLY if content equals `self._owner_payload`. Always reset `self.acquired = False` and `self._owner_payload = ""`.

- [ ] **Step 4: Run tests to verify pass**

Run: `python3 -m unittest discover -s tests -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add timbre/state.py tests/test_timbre.py
git commit -m "fix(state): fail closed on corrupt json and make PidLock recovery atomic"
```

---

### Task 3: Lector and Detector Contract, Shared-Repo, CI, and SHA Fixes (`timbre/models.py`, `timbre/lector.py`, `timbre/detector.py`)

Covers verified Findings #6 (lector), #8, #11, #12, and #14.

**Files:**
- Modify: `timbre/models.py:15,30`
- Modify: `timbre/lector.py:15-25,225-298,470-488,566-570,651-674,774-784,818-867`
- Modify: `timbre/detector.py:108-167`
- Test: `tests/test_lector.py`, `tests/test_detector.py`

**Interfaces:**
- Consumes: `is_valid_github_repo(value: str) -> bool` from Task 1 (`timbre/guard.py`).
- Produces:
  - `CiState = Literal["passing", "failing", "pending", "unknown", "none"]`
  - `VALID_CI_STATES = frozenset({"passing", "failing", "pending", "unknown", "none"})`
  - `reduce_ci_rollup(rollup: Any) -> CiState` returning `"unknown"` when rollup is non-empty and contains unrecognized/stale/empty conclusions, `"none"` only when rollup has zero entries.
  - `_attribute_pr_projects(pr_number: int, candidate_project_ids: list[str], pr_owners: Mapping[int, set[str]], active_worker_project_ids: set[str], terminated_orch_project_ids: set[str], live_project_ids: set[str]) -> list[str]`

- [ ] **Step 1: Write the failing tests in `tests/test_lector.py` and `tests/test_detector.py`**

Add tests in `tests/test_lector.py`:
- `test_status_contract_drift_returns_cli_contract_error`: mock `ao status --json` returning `(1, "", "Error: unknown flag: --json\n")` and `ao --version` returning `0.16.0`; assert `read_foto` returns `CliContractError(ao_version="0.16.0", command="ao status --json", ...)` (and still returns `DaemonOffline` when stderr contains `"connection refused"` or `"daemon not running"`).
- `test_leading_dash_project_or_session_id_and_bad_repo_cache`:
  - Project ID `"-malformed-project"` -> `read_foto` returns `CliContractError` (never raises `LockViolationError`).
  - Worker session ID `"-bad-worker"` -> `read_foto` returns `CliContractError` (never raises `LockViolationError`).
  - `repo_cache.json` containing `"github_repo": "--evil-flag"` -> invalid entry ignored, falls back to `ao project get`, never raises `LockViolationError`.
- `test_case_insensitive_github_repo_dedupe_prevents_pr_leak`:
  - `goncloud-orbit` (`gon0801/goncloud-orbit`) idle with 0 workers, `orbit-temporada-01` (`gon0801/goncloud-Orbit`) with live worker owning PR #712.
  - Assert `gh` called once, `open_prs` contains ONLY `("orbit-temporada-01", 712)`.
- `test_shared_repo_unowned_pr_attributes_to_crashed_project_not_finished_idle_project`:
  - `goncloud-orbit` has idle orch + 0 workers; `orbit-temporada-01` has terminated orch + 0 workers; both share `gon0801/goncloud-Orbit`; GitHub returns open PR #735 with no claiming session.
  - Assert `open_prs` attributes PR #735 to `orbit-temporada-01` (not `goncloud-orbit`), so `detect(None, foto)` emits `F4_orch_terminated` for `orbit-temporada-01` and emits zero `F5_stalled_2h` for `goncloud-orbit`.
- `test_reduce_ci_rollup_stale_or_empty_conclusion_returns_unknown`:
  - `SUCCESS` + `STALE` -> `"unknown"`.
  - `COMPLETED` with empty conclusion -> `"unknown"`.
  - Unknown `StatusContext` state `"STALE"` -> `"unknown"`.
  - `None` and `[]` still return `"none"`.

Add tests in `tests/test_detector.py`:
- `test_f2_pr_approved_blocked_when_ci_state_unknown`: PR approved on `head_sha` with `ci_state="unknown"` -> zero `F2_pr_approved` facts.
- `test_f3_ignores_cancelled_and_stalled_reviews_on_obsolete_target_sha`: PR on `new_sha` (approved, passing CI) with old `cancelled` and old `running` (60m) reviews on `old_sha` -> emits ONLY `F2_pr_approved` for `new_sha`, zero `F3_review_cancelled` and zero `F3_review_stalled`.

- [ ] **Step 2: Run the new tests to verify they fail**

Run: `python3 -m unittest tests.test_lector tests.test_detector -v`
Expected: FAIL across all 7 new tests.

- [ ] **Step 3: Implement fixes in `timbre/models.py`, `timbre/lector.py`, and `timbre/detector.py`**

In `timbre/models.py`:
- Add `"unknown"` to `CiState` and `VALID_CI_STATES`.

In `timbre/lector.py`:
- Import `is_valid_github_repo` from `timbre.guard`.
- In `reduce_ci_rollup`: after checking `has_failing` and `has_pending`, return `"passing"` if `has_passing and not has_unknown`, return `"unknown"` if `has_unknown`, else `"none"`.
- In `_load_repo_cache`: if `repo is not None and not is_valid_github_repo(repo)`, skip the entry (`continue`).
- In `read_foto` step 1 (`ao status --json`): when `status_res.returncode != 0`, check `if _is_daemon_unreachable(status_res) or status_res.returncode in (126, 127): return DaemonOffline(...)`; otherwise return `CliContractError(ao_version=get_ao_version(), command=status_cmd, detail=_format_cmd_error(status_res))`. (Define `get_ao_version` before step 1 check.)
- In `read_foto` step 2 (`project_id`) and `_parse_session_item` (`id`, `projectId`): reject whitespace-only or leading `"-"` IDs (`not value.strip() or value.startswith("-")`) as `CliContractError` BEFORE passing to `run_guarded`.
- In `read_foto` step 5:
  - Deduplicate GitHub repos case-insensitively: map `repo_key = project.github_repo.lower()` to `(canonical_repo, [project_ids])`.
  - Compute `active_worker_project_ids = {s.project_id for s in sessions if s.role == "worker" and not s.is_terminated and s.status != "merged"}`.
  - Compute `terminated_orch_project_ids`: for each project with orchestrator sessions, if it has zero live orchestrators and at least one terminated orchestrator, add `pid`.
  - Update `_attribute_pr_projects(...)`:
    1. If `len(candidate_project_ids) <= 1`, return `candidate_project_ids`.
    2. If `owners` matches any candidate, return `matched`.
    3. Compute `active_or_crashed = [pid for pid in candidate_project_ids if pid in active_worker_project_ids or pid in terminated_orch_project_ids]`; if non-empty, return `active_or_crashed`.
    4. Else return `live` if non-empty, else `candidate_project_ids`.

In `timbre/detector.py`:
- In the review loop (`lines 109-166`): require `if review.target_sha != pr.head_sha: continue` right after `if pr is None: continue` so `F2_pr_approved`, `F3_review_cancelled`, and `F3_review_stalled` only fire on reviews targeting the PR's current `head_sha`.

- [ ] **Step 4: Run tests to verify pass**

Run: `python3 -m unittest discover -s tests -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add timbre/models.py timbre/lector.py timbre/detector.py tests/test_lector.py tests/test_detector.py
git commit -m "fix(lector,detector): fail closed on status drift, unknown CI, stale SHAs, and shared-repo PR attribution"
```

---

### Task 4: Fail-Closed Rule Marker Parsing, CRLF Normalization, and Status Drift (`timbre/rules.py`)

Covers verified Findings #6 (rules), #9, and Review Focus #3.

**Files:**
- Modify: `timbre/rules.py:121-150,203-207,300-375`
- Test: `tests/test_rules.py`

**Interfaces:**
- Consumes: none.
- Produces:
  - `_normalize_newlines(text: str) -> str`
  - `merge_managed_block(existing: str, managed_body: str, *, replace_all: bool = False) -> str` raising `ValueError` on malformed/unclosed/reversed/duplicated markers when `replace_all=False`.

- [ ] **Step 1: Write the failing tests in `tests/test_rules.py`**

Add tests in `tests/test_rules.py`:
- `test_merge_managed_block_rejects_malformed_markers_unless_replace_all`:
  - Unclosed `BLOCK_BEGIN` (`f"{BLOCK_BEGIN}\nstale\nCRITICAL RULE"`) -> raises `ValueError`.
  - Orphan `BLOCK_END` (`f"CRITICAL RULE\n{BLOCK_END}"`) -> raises `ValueError`.
  - Reversed markers (`f"{BLOCK_END}\nfoo\n{BLOCK_BEGIN}"`) -> raises `ValueError`.
  - Duplicate `BLOCK_BEGIN` / `BLOCK_END` pairs -> raises `ValueError`.
  - Same unclosed string with `replace_all=True` -> succeeds and returns clean wrapped block.
- `test_rules_check_and_sync_treat_crlf_as_in_sync`:
  - Project rules stored in AO with `\r\n` line endings matching `merge_managed_block(...)`.
  - Assert `check_project_rules(...).in_sync is True`, `orchestrator_in_sync is True`, `agent_in_sync is True`.
  - Assert `sync_project_rules(...).changed is False`.
- `test_rules_status_contract_drift_returns_cli_contract_error`:
  - `ao status --json` returning `(1, "", "Error: unknown flag: --json\n")` -> `check_project_rules` and `sync_project_rules` return `CliContractError` (not `DaemonOffline`).

- [ ] **Step 2: Run the new tests to verify they fail**

Run: `python3 -m unittest tests.test_rules -v`
Expected: FAIL on all 3 new tests.

- [ ] **Step 3: Implement fixes in `timbre/rules.py`**

In `timbre/rules.py`:
- Add `_normalize_newlines(text: str) -> str`: `return text.replace("\r\n", "\n").replace("\r", "\n")`.
- Update `merge_managed_block`:
  - Normalize `existing_norm = _normalize_newlines(existing)` and `body = _normalize_newlines(managed_body).strip()`.
  - If `replace_all`: return `wrapped`.
  - Count `begin_count = existing_norm.count(BLOCK_BEGIN)` and `end_count = existing_norm.count(BLOCK_END)`.
  - If `begin_count > 1 or end_count > 1`: `raise ValueError("duplicate Timbre rules markers found; fix manually or pass --replace")`.
  - If `begin_count != end_count`: `raise ValueError("unclosed or orphan Timbre rules marker found; fix manually or pass --replace")`.
  - If `begin_count == 1`: find `begin_idx` and `end_idx`; if `end_idx < begin_idx`: `raise ValueError("reversed Timbre rules markers found; fix manually or pass --replace")`; replace slice `[begin_idx : end_idx + len(BLOCK_END)]`.
- Update `_short_hash(text: str) -> str` to hash `_normalize_newlines(text).strip()`.
- In `check_project_rules` and `sync_project_rules`: compare `_normalize_newlines(current_orch).strip() == expected_orch.strip()` (same for `agent`).
- In `_fetch_project_rules`: on `status_res.returncode != 0`, check `if _is_daemon_unreachable(status_res) or status_res.returncode in (126, 127): return DaemonOffline(...)`; else return `CliContractError(ao_version=get_ao_version(), command=status_cmd, detail=_format_cmd_error(status_res))`.

- [ ] **Step 4: Run tests to verify pass**

Run: `python3 -m unittest discover -s tests -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add timbre/rules.py tests/test_rules.py
git commit -m "fix(rules): fail closed on malformed markers and status drift, normalize CRLF"
```

---

### Task 5: Dispatcher Semantics, `silence rm` Streak Reset, and `StateCorruptionError` Handling (`timbre/dispatch.py`, `timbre/cli.py`)

Covers verified Findings #1, #2, #4, #5, #7, #10 (dispatcher/CLI integration), #17, and Review Focus #4 and #5.

**Files:**
- Modify: `timbre/dispatch.py:184-199,259-826`
- Modify: `timbre/cli.py:47-51,479-498,804-835`
- Test: `tests/test_timbre.py`

**Interfaces:**
- Consumes: `StateCorruptionError` from Task 2 (`timbre/state.py`).
- Produces:
  - `TickReport.status: Literal["ok", "busy", "daemon_offline", "cli_contract_error", "state_error"]`
  - `EXIT_STATE_ERROR = 5` in `timbre/cli.py`
  - `_merge_last_foto(prev_foto: Foto | None, curr_foto: Foto, *, only_projects: frozenset[str] | None, deferred_ci_prs: set[tuple[str, int]], failed_gh_repos: set[str]) -> Foto`
  - `_is_cid_not_found(res: CmdResult) -> bool`

- [ ] **Step 1: Write the failing tests in `tests/test_timbre.py`**

Add tests in `tests/test_timbre.py`:
- `test_three_facts_in_single_tick_do_not_auto_silence_healthy_orchestrator`:
  - 3 idle workers in 1 tick -> all 3 sent (`len(world.send_calls) == 3`), `events == ["sent", "sent", "sent"]`, `notifier.messages == []`, `silence.is_silenced("proj-a") is False`, `state.unanswered_streak["proj-a"] == 1`.
  - Next tick (still no wake, 4th fact) -> sent, `streak == 2`. Third tick (still no wake, 5th fact) -> `escalated_unresponsive`, silenced.
- `test_silence_rm_resets_unanswered_streak_and_allows_dispatch`:
  - Auto-silence `proj-a` after 2 unanswered ticks, run `main(["silence", "rm", "proj-a", "--state-dir", td])`, assert `rc == 0`, `TimbreState.load(Path(td) / "state.json").unanswered_streak["proj-a"] == 0`, next tick with new fact dispatches `ao send` (0 new escalations, not re-silenced).
  - Also test `silence rm` when `silence.json` exists and `state.json` does NOT exist -> `rc == 0` and `state.json` is not created.
- `test_exited_orch_deferred_and_recover_only_respects_idle_and_rate_cap`:
  - Non-terminated orchestrator with `activity="exited"` -> `events == ["deferred_not_idle"]`, `send_calls == []`.
  - `pending_send` with orchestrator `activity="active"` -> `events == ["deferred_active"]`, `send_calls == []`.
  - `pending_send` with orchestrator `activity="idle"` and 6 sends in last 60m -> `events == ["escalated_cap"]`, `send_calls == []`, `hourly_sends` stays at 6.
- `test_pending_send_recovers_from_transient_pre_daemon_failure`:
  - Tick 1 `ao send` fails before reaching daemon (`"transient ipc write error"`).
  - Tick 2 `--recover-only` returns `(1, "", "client-message-id ... not found in daemon")`; dispatcher clears `pending_send` and falls through to normal `ao send --steer --client-message-id <same cid> --message ...`, which succeeds (`delivered_to_daemon is True`, `status == "sent"`).
  - Tick with persistent non-"not found" `recover_error` twice clears `pending_send` on the 2nd consecutive failure so it can re-attempt normal `ao send` with the same idempotency key.
- `test_f2_ci_done_preserved_on_defer_transient_gh_and_only_project`:
  - Subcase A (`deferred_active`): tick 1 CI `pending`, tick 2 CI `failing` while orch `active` (`deferred_active`), tick 3 orch `idle` -> tick 3 emits `F2_ci_done` and sends 1 `ao send`.
  - Subcase B (partial/transient `gh` error): `proj-a` (`repo-a`) and `proj-b` (`repo-b`); tick 1 both `pending`; tick 2 `repo-a` succeeds (`passing`), `repo-b` times out (`gh_errors` contains `repo-b`); tick 3 `repo-b` recovers as `passing` -> `proj-a` alerted on tick 2, `proj-b` alerted on tick 3 (neither lost).
  - Subcase C (`--only-project proj-a`): while `proj-b` has a pending David retry, a wake candidate, and a CI `pending -> passing` transition, tick 2 with `--only-project proj-a` does NOT send `proj-b`'s Telegram retry, does NOT mutate `proj-b`'s `unanswered_streak`/`last_alert_check`, and tick 3 (unfiltered) still detects and sends `proj-b`'s `F2_ci_done`.
- `test_corrupt_state_or_silence_fails_closed_without_sending_or_overwriting`:
  - Corrupt `silence.json` and `state.json` -> `run_tick` returns `status="state_error"`, `send_calls == []`, sends 1 Telegram alert, leaves corrupt files intact on disk; CLI `timbre tick` exits with `EXIT_STATE_ERROR` (`5`).
- `test_tick_dry_run_does_not_create_repo_cache_json`:
  - `main(["tick", "--dry-run", "--state-dir", fresh_dir])` -> `rc == 0` and `repo_cache.json` does not exist in `fresh_dir` (and directory contains no state files written).

- [ ] **Step 2: Run the new tests to verify they fail**

Run: `python3 -m unittest tests.test_timbre -v`
Expected: FAIL across all 7 new tests.

- [ ] **Step 3: Implement dispatcher and CLI fixes in `timbre/dispatch.py` and `timbre/cli.py`**

In `timbre/dispatch.py`:
- Extend `TickReport.status` with `"state_error"`.
- Catch `StateCorruptionError` around `TimbreState.load(state_path)` and `SilenceStore.load(silence_path)`:
  - Do NOT overwrite either file.
  - Record `state_corruption_error` event (unless `config.dry_run`), notify David via `active_notifier` (unless `config.dry_run`), and return `TickReport(status="state_error", ...)`.
- Pass `repo_cache_path=None if config.dry_run else repo_cache_path` to `read_foto(...)`. When `config.dry_run` is True, skip `state_dir.mkdir(...)` and `PidLock` acquisition (use `contextlib.nullcontext()`) so `--dry-run` creates zero files in a fresh `state_dir`.
- Scope Step 1 (`pending_david_alerts` retry) and Step 3 (`last_alert_check` wake check): when `config.only_projects is not None`, skip items whose `project_id` is not `None` and not in `config.only_projects` (keep skipped `pending_david_alerts` in `remaining`).
- Track `streak_incremented_this_tick: set[str] = set()` and `deferred_ci_prs: set[tuple[str, int]] = set()`.
- In Step 5 per-fact dispatch for `target == "orchestrator"`:
  1. Check `if orch.activity != "idle":` FIRST (before `pending_send` recovery):
     - Emit `"deferred_active"` when `orch.activity == "active"`, else `"deferred_not_idle"` (including `"activity": orch.activity`).
     - If `hecho.kind == "F2_ci_done"`, extract PR number from `hecho.fact_key` (format `f2b:{pid}:pr{num}:...`) and add `(pid, num)` to `deferred_ci_prs`.
     - `continue`.
  2. Check `rate_cap_per_hour` BEFORE BOTH `pending_send` recovery and new sends so neither can exceed `rate_cap_per_hour` (prune `state.hourly_sends[pid]` against `captured_at - timedelta(minutes=60)` and escalate `rate_cap_6_per_hour` if `len(recent) >= config.rate_cap_per_hour`).
  3. In `pending_send` recovery:
     - On `res.returncode == 0`: mark `"sent"`, append `hourly_sends`, set `last_alert_check`, and increment `unanswered_streak[pid]` ONLY if `pid not in streak_incremented_this_tick` (then add `pid` to `streak_incremented_this_tick`).
     - On `res.returncode != 0`: log `"recover_error"`. Check `_is_cid_not_found(res)` (case-insensitive `"not found"` or `"unknown client-message-id"` in stderr/stdout) OR increment `prior["recover_failures"] = int(prior.get("recover_failures", 0)) + 1`. If `_is_cid_not_found(res)` or `prior["recover_failures"] >= 2`: delete `state.sent_keys[hecho.fact_key]`, save state, and fall through to normal `ao send` (using the SAME deterministic `cid = fact_client_message_id(hecho.fact_key)`), instead of `continue`. Otherwise `state.save(state_path)` and `continue`.
  4. Check `unanswered_streak >= config.max_unanswered_alerts` before new sends (escalate `orch_unresponsive_2_alerts` and silence project).
  5. On normal `ao send` success (`res.returncode == 0`): increment `unanswered_streak[pid]` ONLY if `pid not in streak_incremented_this_tick` (then add `pid` to `streak_incremented_this_tick`).
  6. On normal `ao send` failure (`res.returncode != 0`): if `hecho.kind == "F2_ci_done"`, add `(pid, num)` to `deferred_ci_prs`.
- Implement `_merge_last_foto(prev_foto, curr_foto, *, only_projects, deferred_ci_prs, failed_gh_repos) -> Foto`:
  - If `prev_foto is None`, return `curr_foto`.
  - Derive `failed_gh_repos` from `curr_foto.gh_errors` matched against `project.github_repo.lower()` for projects in `curr_foto.projects`.
  - For projects excluded by `only_projects` or whose `github_repo.lower()` is in `failed_gh_repos`: keep `prev_foto.open_prs` entries for those `project_id`s instead of `curr_foto.open_prs`.
  - For `(pid, pr_num)` in `deferred_ci_prs`: replace `curr_foto`'s `PrSnapshot` with `prev_foto`'s `PrSnapshot` for `(pid, pr_num)` (preserving `ci_state="pending"`).
  - Save merged foto via `save_last_foto(last_foto_path, merged_foto)`.

In `timbre/cli.py`:
- Define `EXIT_STATE_ERROR = 5`.
- In `_handle_silence` (`rm`): after `store.save(silence_path)`, if `(state_dir / "state.json").is_file()`, load `TimbreState`, set `state.unanswered_streak[args.project_id] = 0`, `state.last_alert_check.pop(args.project_id, None)`, and `state.save(state_path)`.
- In `main` (`tick`): return `EXIT_STATE_ERROR` when `report.status == "state_error"`.

- [ ] **Step 4: Run tests to verify pass**

Run: `python3 -m unittest discover -s tests -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add timbre/dispatch.py timbre/cli.py tests/test_timbre.py
git commit -m "fix(dispatch,cli): fix same-tick streak, silence rm reset, idle/cap guards, pending_send recovery, F2_ci_done retention, and dry-run purity"
```

---

### Task 6: Windows `run_tick.py` Logging, `autostart` CLI Consistency, and Safe Non-UTF-8 Stdout (`run_tick.py`, `timbre/autostart.py`, `timbre/cli.py`)

Covers verified Findings #15, #16, and #18.

**Files:**
- Modify: `run_tick.py:1-47`
- Modify: `timbre/autostart.py:111-120,185`
- Modify: `timbre/cli.py:13-18,502-591,714-727`
- Test: `tests/test_timbre.py`

**Interfaces:**
- Consumes: `format_cmdline` (`timbre/guard.py`), `main` (`timbre/cli.py`).
- Produces:
  - `resolve_windows_pyw(python_bin: str | None = None) -> str` in `timbre/autostart.py` (replaces private `_resolve_windows_pyw`).
  - `_prepare_output_stream(stdout: TextIO | None) -> TextIO` and `class _SafeTextWriter` in `timbre/cli.py`.

- [ ] **Step 1: Write the failing tests in `tests/test_timbre.py`**

Add tests in `tests/test_timbre.py`:
- `test_run_tick_pythonw_silent_on_offline_and_logs_uncaught_traceback`:
  - Subprocess invoking `run_tick.py` with `sys.stdout = sys.stderr = None` and mocked `resolve_ao_binary = lambda **kw: None` 3 times -> `rc == 0`, `task.stdout.log` is `""` (no un-newlined `[<ts>] ` spam).
  - Subprocess invoking `run_tick.py` with `sys.stdout = sys.stderr = None` and mocked `cli.main` raising `RuntimeError("BOOM_TRACEBACK")` -> `rc == 1`, `task.stderr.log` contains `"RuntimeError: BOOM_TRACEBACK"` and `"Traceback"`.
- `test_autostart_render_matches_install_windows_cross_render_and_relative_state_dir`:
  - Mock `sys.platform = "win32"` and `sys.executable = "<tmp>/python.exe"` with sibling `pythonw.exe` -> `autostart render --json` and `autostart install --dry-run --json` emit identical `/TR` starting with `"<tmp>/pythonw.exe"`.
  - On macOS, `autostart render --platform win32 --repo-dir 'C:\Users\gon\dev\goncloud-timbre' --state-dir 'C:\Users\gon\AppData\Local\timbre' --json` -> `/TR` starts with `"pyw.exe" "C:\Users\gon\dev\goncloud-timbre\run_tick.py"` (no macOS CWD prefix).
  - On macOS, `autostart render --platform darwin --state-dir rel/state` -> parsed plist `ProgramArguments` and `StandardOutPath` use absolute resolved path ending in `/rel/state`.
- `test_cli_handles_ascii_and_cp1252_stdout_without_unicode_encode_error`:
  - Subprocess `python3 -m timbre rules show` with `PYTHONIOENCODING=ascii` and `PYTHONUTF8=0` -> `rc == 0`.
  - Subprocess `python3 -m timbre rules show --rules-dir <tmp> --json` containing `"Regla: ✅ verificar PR"` with `PYTHONIOENCODING=cp1252` and `PYTHONUTF8=0` -> `rc == 0` and valid JSON output.

- [ ] **Step 2: Run the new tests to verify they fail**

Run: `python3 -m unittest tests.test_timbre -v`
Expected: FAIL across all 3 new tests.

- [ ] **Step 3: Implement fixes in `run_tick.py`, `timbre/autostart.py`, and `timbre/cli.py`**

In `run_tick.py`:
- When `sys.stdout is None or sys.stderr is None`:
  - Open `task.stdout.log` and `task.stderr.log` (`encoding="utf-8"`).
  - Pass an `io.StringIO()` capture buffer as `stdout` to `main(cli_argv, stdout=buf)` (keep `sys.stderr = err_fh`, `sys.stdout = buf`).
  - Wrap `main(...)` in `try ... except SystemExit: raise` and `except BaseException:`: write `[<utc_ts>]\n` + `traceback.format_exc()` to `err_fh`, flush `err_fh`, and `raise SystemExit(1)`.
  - If `buf.getvalue()` is non-empty, prefix each line (or write `[<utc_ts>] ` + text ensuring trailing `\n`) to `out_fh` and flush. If empty (for example `daemon_offline`), write nothing to `task.stdout.log`.

In `timbre/autostart.py`:
- Rename `_resolve_windows_pyw` to `resolve_windows_pyw(python_bin: str | None = None) -> str` and update its caller in `install_autostart`.

In `timbre/cli.py`:
- Import `resolve_windows_pyw` from `timbre.autostart`.
- In `_handle_autostart`:
  - Compute `host_platform = "darwin" if sys.platform == "darwin" else "win32"` and `is_host = (target_platform == host_platform)`.
  - For `repo_dir`: if `args.repo_dir is not None`, use `Path(args.repo_dir).resolve()` if `is_host` else `Path(args.repo_dir)`.
  - For `state_dir`: if `args.state_dir is not None`, use `Path(args.state_dir).resolve()` if `is_host` else `Path(args.state_dir)`.
  - In `render` for `win32`: pass `pyw_bin=resolve_windows_pyw(None)` to `render_windows_schtasks_args`.
- Add `_SafeTextWriter` wrapper (or `_prepare_output_stream(stdout: TextIO | None) -> TextIO`):
  - If `stdout is None`: take `sys.stdout`; if `hasattr(out, "reconfigure")`, attempt `out.reconfigure(encoding="utf-8", errors="replace")` when `(getattr(out, "encoding", "") or "").lower().replace("-", "") != "utf8"`.
  - Wrap writes so if `out.write(text)` still raises `UnicodeEncodeError` (for example redirected non-reconfigurable stream in `cp1252`/`ascii`), fall back to encoding with `out.encoding or "ascii"` using `errors="backslashreplace"` and decoding back to `str` before writing.

- [ ] **Step 4: Run full test suite to verify pass**

Run: `python3 -m unittest discover -s tests -v`
Expected: PASS (all existing 74 tests + all new regression tests pass with zero warnings or errors).

- [ ] **Step 5: Commit**

```bash
git add run_tick.py timbre/autostart.py timbre/cli.py tests/test_timbre.py
git commit -m "fix(cli,autostart,run_tick): fix pythonw logging, autostart render parity, and non-UTF8 stdout"
```

---

## Final Verification Gate (After Task 6)

- [ ] Run full test suite on macOS: `python3 -m unittest discover -s tests -v` (0 failures, 0 errors, AST guard audit passes).
- [ ] Run `python3 -m timbre tick --dry-run --state-dir /tmp/timbre-verify-dryrun` and confirm `/tmp/timbre-verify-dryrun` has no `repo_cache.json` created (then delete `/tmp/timbre-verify-dryrun`).
- [ ] Verify `git status --short` is clean before deciding whether to push and pull on Mac Mini and Gon-PC.
