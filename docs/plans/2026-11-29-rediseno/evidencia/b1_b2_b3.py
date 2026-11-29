import json, sys, tempfile
from datetime import datetime, timezone
from pathlib import Path
ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(ROOT))
from timbre.guard import CmdResult
from timbre.lector import read_foto
from timbre.dispatch import run_tick, NotifyResult, TickConfig
from timbre.rules import check_project_rules

NOW = datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc)
def sess(sid, pid, role, **kw):
    d = {"id": sid, "projectId": pid, "role": role, "status": "working", "activity": "idle",
         "lastActivityAt": "2026-11-29T11:00:00Z", "updatedAt": "2026-11-29T11:00:00Z",
         "isTerminated": False, "prs": []}
    d.update(kw); return d
EMPTY_GET = json.dumps({"transcript": {"entries": [], "turns": [], "hasMoreBefore": False}})

def make_runner(sessions, fail_review_for=None, fail_get_for=None):
    def runner(argv, timeout):
        a = argv[1:]
        if a == ["status", "--json"]: return CmdResult(0, json.dumps({"state": "ready"}), "")
        if a == ["--version"]: return CmdResult(0, "ao 0.15.7", "")
        if a == ["project", "ls", "--json"]:
            return CmdResult(0, json.dumps({"projects": [{"id": "alpha"}, {"id": "beta"}]}), "")
        if a[:2] == ["project", "get"]:
            return CmdResult(0, json.dumps({"project": {"id": a[2], "repo": None}}), "")
        if a[:2] == ["session", "ls"]: return CmdResult(0, json.dumps({"data": sessions}), "")
        if a[:2] == ["session", "get"]:
            if a[2] == fail_get_for: return CmdResult(1, "", f"session {a[2]} not found")
            return CmdResult(0, EMPTY_GET, "")
        if a[:2] == ["review", "ls"]:
            if a[2] == fail_review_for: return CmdResult(1, "", f"session {a[2]} not found")
            return CmdResult(0, json.dumps({"reviews": []}), "")
        return CmdResult(1, "", "unexpected " + " ".join(a))
    return runner

base = [sess("alpha-orch", "alpha", "orchestrator"), sess("alpha-1", "alpha", "worker"),
        sess("beta-orch", "beta", "orchestrator"), sess("beta-1", "beta", "worker")]
now = lambda: NOW

def show(label, out):
    print(f"{label}: {type(out).__name__} {getattr(out, 'detail', '')!r} {getattr(out, 'command', '')!r}")

show("A baseline", read_foto(runner=make_runner(base), ao_bin="ao", gh_bin="gh", now=now))
show("B unknown role in beta", read_foto(runner=make_runner(base + [sess("beta-r", "beta", "reviewer")]), ao_bin="ao", gh_bin="gh", now=now))
no_act = sess("beta-2", "beta", "worker"); del no_act["activity"]
show("C missing activity in beta", read_foto(runner=make_runner(base + [no_act]), ao_bin="ao", gh_bin="gh", now=now))
show("D review ls fails for beta-1", read_foto(runner=make_runner(base, fail_review_for="beta-1"), ao_bin="ao", gh_bin="gh", now=now))
show("E session get fails for beta-1", read_foto(runner=make_runner(base, fail_get_for="beta-1"), ao_bin="ao", gh_bin="gh", now=now))

# F: David gets one Telegram per vanished worker
sent = []
notifier = lambda text: (sent.append(text), NotifyResult(ok=True, detail="ok"))[1]
with tempfile.TemporaryDirectory() as d:
    for sid in ("beta-1", "alpha-1"):
        r = run_tick(state_dir=Path(d), machine="mac.lan", runner=make_runner(base, fail_review_for=sid),
                     notifier=notifier, ao_bin="ao", gh_bin="gh", now=now)
        print(f"F tick with {sid} vanishing: status={r.status}")
print(f"F telegrams to David: {len(sent)}")

# G: timeout on `project get` -> lector vs rules
def timeout_runner(argv, timeout):
    a = argv[1:]
    if a == ["status", "--json"]: return CmdResult(0, json.dumps({"state": "ready"}), "")
    if a == ["--version"]: return CmdResult(0, "ao 0.15.7", "")
    if a == ["project", "ls", "--json"]: return CmdResult(0, json.dumps({"projects": [{"id": "alpha"}]}), "")
    if a[:2] == ["project", "get"]: return CmdResult(124, "", "command timed out after 10.0s")
    return CmdResult(1, "", "x")
show("G lector, project get timeout", read_foto(runner=timeout_runner, ao_bin="ao", gh_bin="gh", now=now))
show("G rules,  project get timeout", check_project_rules("alpha", runner=timeout_runner, ao_bin="ao"))
