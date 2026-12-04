"""Run an Aidford scheduled action without creating a Windows console."""
from __future__ import annotations

import json
import subprocess
import sys
import traceback
from pathlib import Path


def main():
    root = Path(__file__).resolve().parent
    name = sys.argv[1]
    if name not in {"runtime", "tunnel"}:
        raise ValueError("unknown Aidford scheduled action")
    with (root / f"{name}-background.log").open("ab", buffering=0) as log:
        try:
            actions = json.loads((root / "background-tasks.json").read_text(encoding="utf-8"))
            action = actions[name]
            executable = action["Execute"]
            command_line = subprocess.list2cmdline([executable])
            if action["Arguments"]:
                command_line += " " + action["Arguments"]
            return subprocess.run(
                command_line,
                executable=executable,
                cwd=action["WorkingDirectory"] or root,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                creationflags=subprocess.CREATE_NO_WINDOW,
            ).returncode
        except Exception:
            log.write(traceback.format_exc().encode("utf-8"))
            return 1


if __name__ == "__main__":
    raise SystemExit(main())
