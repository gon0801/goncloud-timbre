#!/usr/bin/env python3
"""Minimal entrypoint for Windows schtasks /TR without inline quoting or length issues."""

from __future__ import annotations

from datetime import datetime, timezone
import io
from pathlib import Path
import sys
import traceback

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from timbre.cli import main  # noqa: E402
from timbre.state import default_state_dir  # noqa: E402


def _resolve_state_dir(argv: list[str]) -> Path:
    for idx, tok in enumerate(argv):
        if tok == "--state-dir" and idx + 1 < len(argv):
            return Path(argv[idx + 1])
        if tok.startswith("--state-dir="):
            return Path(tok.split("=", 1)[1])
    return default_state_dir()


if __name__ == "__main__":
    cli_argv = ["tick", *sys.argv[1:]]
    if sys.stdout is None or sys.stderr is None:
        sdir = _resolve_state_dir(sys.argv[1:])
        sdir.mkdir(parents=True, exist_ok=True)
        out_fh = (sdir / "task.stdout.log").open("a", encoding="utf-8")
        err_fh = (sdir / "task.stderr.log").open("a", encoding="utf-8")
        buf = io.StringIO()
        sys.stdout = buf
        sys.stderr = err_fh
        try:
            rc = main(cli_argv, stdout=buf)
        except SystemExit:
            raise
        except BaseException:
            ts = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
            err_fh.write(f"[{ts}]\n{traceback.format_exc()}")
            err_fh.flush()
            raise SystemExit(1)
        finally:
            output = buf.getvalue()
            if output:
                ts = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
                out_fh.write(f"[{ts}] {output}")
                if not output.endswith("\n"):
                    out_fh.write("\n")
                out_fh.flush()
            err_fh.flush()
            out_fh.close()
            err_fh.close()
        raise SystemExit(rc)
    raise SystemExit(main(cli_argv))
