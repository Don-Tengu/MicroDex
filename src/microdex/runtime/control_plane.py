"""Keep future control-plane imports out of the mutable launch directory."""

from pathlib import Path
import sys


def secure_import_search_path() -> None:
    """Drop implicit cwd imports before any model-requested code can run.

    Installed package paths remain available and are protected against tool
    writes by PermissionProfile. Already imported package __path__ entries
    remain valid, including editable Microdex installations.
    """

    launch_directory = Path.cwd().resolve()
    sys.path[:] = [
        str(Path(entry).resolve())
        for entry in sys.path
        if entry and Path(entry).resolve() != launch_directory
    ]
