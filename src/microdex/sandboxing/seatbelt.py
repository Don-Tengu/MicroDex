"""Compile a path-based macOS Seatbelt policy for one frozen execution plan.

The profile is generated from trusted syntax. Filesystem paths are separate
sandbox-exec parameters, never executable SBPL text. There is no unsandboxed
fallback and no claim of inode-level or container-style process isolation.
"""

import os
from pathlib import Path
import sys

from microdex.permissions import PermissionDenied, PermissionProfile, validate_write_anchor


class SandboxUnavailable(RuntimeError):
    """The requested OS enforcement cannot be installed."""


_EXECUTABLE = Path("/usr/bin/sandbox-exec")


def _within(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


def _check_write_anchor(path: Path) -> None:
    """Do not bind reusable authority to mutable symlink components."""

    try:
        validate_write_anchor(path)
    except PermissionDenied as exc:
        raise SandboxUnavailable(str(exc)) from exc


# This deliberately small runtime allowance does not grant app extensions,
# user preferences, arbitrary Mach services, Unix sockets or terminal access.
_BASE = """(version 1)
(deny default)
(allow process-exec)
(allow process-fork)
(allow signal (target same-sandbox))
(allow process-info* (target same-sandbox))
(allow file-write-data (literal "/dev/null") (literal "/dev/zero"))
(allow file-write-data (literal "/dev/fd/1") (literal "/dev/fd/2"))
(allow sysctl-read
  (sysctl-name-prefix "hw.")
  (sysctl-name-prefix "machdep.cpu.")
  (sysctl-name-prefix "kern.os")
  (sysctl-name "kern.argmax")
  (sysctl-name "kern.hostname")
  (sysctl-name "kern.maxfilesperproc")
  (sysctl-name "kern.usrstack64")
  (sysctl-name "kern.version")
  (sysctl-name "kern.secure_kernel")
  (sysctl-name "sysctl.proc_cputype")
  (sysctl-name "vm.loadavg"))
(allow mach-lookup (global-name "com.apple.system.opendirectoryd.libinfo"))
(deny system-fcntl (fcntl-command 80 110))
"""

_NETWORK = """(allow network-outbound (remote ip "*:*"))
(allow system-socket (require-all (socket-domain AF_SYSTEM) (socket-protocol 2)))
(allow mach-lookup
  (global-name "com.apple.SystemConfiguration.DNSConfiguration")
  (global-name "com.apple.SystemConfiguration.configd")
  (global-name "com.apple.networkd")
  (global-name "com.apple.ocspd")
  (global-name "com.apple.trustd.agent")
  (global-name "com.apple.TrustEvaluationAgent")
  (global-name "com.apple.SecurityServer"))
"""


class SeatbeltBackend:
    def check_available(self) -> None:
        if sys.platform != "darwin":
            raise SandboxUnavailable("native tool sandbox currently requires macOS; Linux has no backend")
        if not _EXECUTABLE.is_file() or not os.access(_EXECUTABLE, os.X_OK):
            raise SandboxUnavailable("required sandbox executable is unavailable: /usr/bin/sandbox-exec")

    def prepare(
        self,
        profile: PermissionProfile,
        argv: list[str],
        cwd: Path,
        env: dict[str, str],
    ) -> list[str]:
        del env  # The supervisor constructs and passes the child's exact environment.
        self.check_available()
        if not argv or not Path(argv[0]).is_absolute():
            raise SandboxUnavailable("sandbox commands require a fixed absolute executable path")
        if not cwd.is_dir():
            raise SandboxUnavailable(f"working directory is unavailable: {cwd}")

        params: list[str] = []

        def parameter(path: Path) -> str:
            if "\x00" in str(path):
                raise SandboxUnavailable("sandbox paths cannot contain NUL")
            key = f"PATH_{len(params)}"
            params.append(f"-D{key}={path}")
            return f'(param "{key}")'

        def root_match(path: Path, recursive: bool = True) -> str:
            value = parameter(path)
            if recursive:
                return f"(require-any (literal {value}) (subpath {value}))"
            return f"(literal {value})"

        deny_reads = list(profile.read_denied_roots)
        hard_writes = [*deny_reads, *profile.immutable_write_roots]
        read_filter = "(require-all (subpath \"/\") " + " ".join(
            f"(require-not {root_match(path)})" for path in deny_reads
        ) + ")"
        sections = [_BASE, f"(allow file-read* file-map-executable {read_filter})"]
        anchors: set[Path] = set()
        exclusions_for_anchors: set[Path] = set(hard_writes)

        for grant in profile.writable_grants:
            _check_write_anchor(grant.path)
            exclusions = list(hard_writes)
            is_additional = grant in profile.additional_grants
            for metadata in profile.metadata_roots:
                # A precise approved root inside metadata may reopen that
                # subtree; a grant to a broader ancestor does not reopen it.
                if not (is_additional and _within(grant.path, metadata)):
                    exclusions.append(metadata)
                    exclusions_for_anchors.add(metadata)
            parts = [root_match(grant.path, grant.recursive)]
            parts.extend(f"(require-not {root_match(path)})" for path in exclusions)
            sections.append(f"(allow file-write* (require-all {' '.join(parts)}))")
            if grant.recursive:
                anchors.add(grant.path)

        # Denying a leaf's writes is insufficient if a writable ancestor can
        # be renamed to move the leaf outside its protected path.
        for protected in exclusions_for_anchors:
            for ancestor in protected.parents:
                if any(grant.recursive and _within(ancestor, grant.path) for grant in profile.writable_grants):
                    anchors.add(ancestor)
        for anchor in sorted(anchors, key=str):
            sections.append(
                "(deny file-write-unlink (require-all (vnode-type DIRECTORY) "
                f"(literal {parameter(anchor)})))"
            )
        # Explicit denies prevent small device allowances or future runtime
        # additions from reopening immutable sensitive paths.
        for path in deny_reads:
            sections.append(f"(deny file-read* file-write* {root_match(path)})")
        for path in profile.immutable_write_roots:
            sections.append(f"(deny file-write* {root_match(path)})")
        if profile.network_access:
            sections.append(_NETWORK)
        return [str(_EXECUTABLE), "-p", "\n".join(sections), *params, "--", *argv]
