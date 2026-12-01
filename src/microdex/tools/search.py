"""Prepare ripgrep arguments without executing on the host."""

from typing import TYPE_CHECKING

from microdex.tools.paths import resolve_workspace_path

if TYPE_CHECKING:
    from microdex.schemas import RgArgs


def search_argv(args: "RgArgs", cwd: str) -> list[str]:
    target = resolve_workspace_path(cwd, args.path, default=".")
    command = ["rg", "--line-number", "--no-heading", "--color=never"]
    if args.glob:
        command.extend(["--glob", args.glob])
    command.extend(["--", args.pattern, str(target)])
    return command
