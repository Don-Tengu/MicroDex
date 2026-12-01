"""Bounded UTF-8 reads, called only by the sandbox worker."""

from typing import TYPE_CHECKING

from microdex import constants
from microdex.tools.paths import resolve_workspace_path

if TYPE_CHECKING:
    from microdex.agent.state import ToolResult
    from microdex.schemas import ReadFileArgs


def read_file(args: "ReadFileArgs", cwd: str) -> "ToolResult":
    try:
        path = resolve_workspace_path(cwd, args.path)
        with path.open("rb") as stream:
            raw = stream.read(constants.EXEC_OUTPUT_CAP_BYTES + 1)
        truncated = len(raw) > constants.EXEC_OUTPUT_CAP_BYTES
        raw = raw[: constants.EXEC_OUTPUT_CAP_BYTES]
        output = raw.decode("utf-8", errors="replace" if truncated else "strict")
        if truncated:
            output += constants.TRUNCATION_MARKER
        return {"ok": True, "output": output}
    except (OSError, UnicodeError, ValueError) as exc:
        return {"ok": False, "output": f"{args.path}: {exc}"}
