"""Private stdlib-only file worker, launched inside Seatbelt with -I -S."""

import json
from pathlib import Path
import sys
from types import SimpleNamespace

# This is the installed package location, never the tool's working directory.
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from microdex.tools.filesystem import read_file
from microdex.tools.patch import apply_patch


def main() -> int:
    try:
        request = json.load(sys.stdin)
        name = request["name"]
        handler = {"read_file": read_file, "apply_patch": apply_patch}.get(name)
        if handler is None:
            raise ValueError(f"unknown file worker tool: {name}")
        result = handler(SimpleNamespace(**request["arguments"]), request["cwd"])
    except Exception as exc:
        result = {"ok": False, "output": f"{type(exc).__name__}: {exc}"}
    json.dump(result, sys.stdout, ensure_ascii=False)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
