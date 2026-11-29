import os, sys, tempfile, time, json
from pathlib import Path
from datetime import datetime, timezone, timedelta
ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
from timbre.state import PidLock
from timbre.dispatch import run_tick
from test_timbre import FakeAoWorld, FakeNotifier

# 1. PID reuse: a lock left by a crashed tick whose PID now belongs to a live process
with tempfile.TemporaryDirectory() as d:
    p = Path(d) / "timbre.lock"
    p.write_text(f"{os.getppid()}:deadbeef\n")
    old = time.time() - 3600
    os.utime(p, (old, old))
    lk = PidLock(p)
    print("1 PID reused, 1h old lock -> acquired:", lk.acquire())

# 2. Unreadable last_foto.json loses the F9 of a worker that appears that tick
def sess(sid, role, act="idle", last="2026-11-29T11:59:00Z"):
    return {"id": sid, "projectId": "proj-a", "role": role, "status": "working", "activity": act,
            "lastActivityAt": last, "updatedAt": last, "isTerminated": False, "prs": []}
t0 = datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc)
for corrupt in (False, True):
    with tempfile.TemporaryDirectory() as d:
        sd = Path(d)
        world = FakeAoWorld(sessions=[sess("orch-1", "orchestrator")])
        run_tick(state_dir=sd, machine="m", runner=world, notifier=FakeNotifier(), ao_bin="ao", gh_bin="gh", now=lambda: t0)
        if corrupt:
            data = json.loads((sd/"last_foto.json").read_text()); data["sessions"][0]["role"] = "reviewer"
            (sd/"last_foto.json").write_text(json.dumps(data))
        world.sessions.append(sess("w-new", "worker", act="active", last="2026-11-29T12:00:30Z"))
        sends = []
        for i in range(1, 4):
            run_tick(state_dir=sd, machine="m", runner=world, notifier=FakeNotifier(), ao_bin="ao", gh_bin="gh", now=lambda i=i: t0 + timedelta(minutes=i))
        f9 = [c for c in world.send_calls if "F9_worker_new" in " ".join(c)]
        print(f"2 last_foto corrupt={corrupt}: F9 sends = {len(f9)}")
