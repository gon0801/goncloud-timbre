"""B4 probe: two notices for an already-unanswered project in one tick."""
import json, sys, tempfile
from datetime import datetime, timezone
from pathlib import Path
ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(ROOT))
from timbre.guard import CmdResult
from timbre.dispatch import run_tick, NotifyResult
from timbre.state import TimbreState

NOW = datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc)
def sess(sid, pid, role, **kw):
    d = {"id": sid, "projectId": pid, "role": role, "status": "working", "activity": "idle",
         "lastActivityAt": "2026-11-29T11:00:00Z", "updatedAt": "2026-11-29T11:00:00Z",
         "isTerminated": False, "prs": []}
    d.update(kw); return d
sessions = [sess("a-orch", "alpha", "orchestrator", lastActivityAt="2026-11-29T10:00:00Z"),
            sess("a-1", "alpha", "worker"), sess("a-2", "alpha", "worker", lastActivityAt="2026-11-29T11:01:00Z")]
def runner(argv, timeout):
    a = argv[1:]
    if a == ["status", "--json"]: return CmdResult(0, json.dumps({"state": "ready"}), "")
    if a == ["--version"]: return CmdResult(0, "ao 0.15.7", "")
    if a == ["project", "ls", "--json"]: return CmdResult(0, json.dumps({"projects": [{"id": "alpha"}]}), "")
    if a[:2] == ["project", "get"]: return CmdResult(0, json.dumps({"project": {"id": a[2], "repo": None}}), "")
    if a[:2] == ["session", "ls"]: return CmdResult(0, json.dumps({"data": sessions}), "")
    if a[:2] == ["session", "get"]: return CmdResult(0, json.dumps({"transcript": {"entries": [], "turns": [], "hasMoreBefore": False}}), "")
    if a[:2] == ["review", "ls"]: return CmdResult(0, json.dumps({"reviews": []}), "")
    if a[0] == "send": return CmdResult(0, "ok", "")
    return CmdResult(1, "", "unexpected")
sent = []
with tempfile.TemporaryDirectory() as d:
    st = TimbreState(); st.unanswered_streak["alpha"] = 2; st.save(Path(d) / "state.json")
    r = run_tick(state_dir=Path(d), machine="mac.lan", runner=runner,
                 notifier=lambda t: (sent.append(t), NotifyResult(True, "ok"))[1], ao_bin="ao", gh_bin="gh", now=lambda: NOW)
    print("status", r.status, "events", [a["event"] for a in r.actions])
print("telegrams:", len(sent))
for t in sent: print("---", t.splitlines()[1][:80])
