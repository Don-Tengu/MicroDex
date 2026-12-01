"""Immutable session authority and single-call permission extensions.

Path checks are useful for planning and errors; the execution backend enforces
the same authority in the OS. Neither layer provides inode-level isolation for
pre-existing hard links or isolation from other processes owned by the user.
"""

from dataclasses import dataclass, replace
import os
from pathlib import Path
import sys
from typing import Literal


class PermissionDenied(ValueError):
    """A request would remove an immutable restriction."""


def _absolute(path: Path | str) -> Path:
    return Path(os.path.abspath(Path(path).expanduser()))


def normalize_path(cwd: Path | str, value: Path | str) -> Path:
    """Resolve a path without conflating cwd with an authorization boundary."""

    raw = Path(value).expanduser()
    if not raw.is_absolute():
        raw = Path(cwd) / raw
    return raw.resolve(strict=False)


def _within(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


def _aliases(path: Path | str) -> tuple[Path, ...]:
    logical = _absolute(path)
    resolved = logical.resolve(strict=False)
    return (logical,) if logical == resolved else (logical, resolved)


def _unique(paths) -> tuple[Path, ...]:
    return tuple(sorted(set(paths), key=str))


def validate_write_anchor(path: Path | str) -> None:
    """Reject mutable symlink components before constructing authority."""

    absolute = _absolute(path)
    platform_aliases = {Path("/tmp"), Path("/var"), Path("/etc")}
    for component in (*reversed(absolute.parents), absolute):
        if component.is_symlink() and component not in platform_aliases:
            raise PermissionDenied(f"writable authority contains a symlink: {component}")


@dataclass(frozen=True, slots=True)
class PermissionConfig:
    sandbox: Literal["workspace-write", "read-only"] = "workspace-write"
    approval_policy: Literal["on-request", "untrusted", "never"] = "on-request"
    writable_roots: tuple[Path, ...] = ()
    deny_read: tuple[Path, ...] = ()
    network_access: bool = False

    def __post_init__(self) -> None:
        if self.sandbox not in {"workspace-write", "read-only"}:
            raise ValueError("sandbox must be workspace-write or read-only")
        if self.approval_policy not in {"on-request", "untrusted", "never"}:
            raise ValueError("approval policy must be on-request, untrusted, or never")
        if not isinstance(self.network_access, bool):
            raise ValueError("network_access must be a boolean")
        object.__setattr__(self, "writable_roots", tuple(Path(p) for p in self.writable_roots))
        object.__setattr__(self, "deny_read", tuple(Path(p) for p in self.deny_read))


@dataclass(frozen=True, slots=True)
class WriteGrant:
    path: Path
    recursive: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "path", _absolute(self.path))
        if not isinstance(self.recursive, bool):
            raise ValueError("recursive must be a boolean")

    def covers(self, path: Path) -> bool:
        return path == self.path or (self.recursive and _within(path, self.path))

    def as_dict(self) -> dict:
        return {"path": str(self.path), "recursive": self.recursive}


@dataclass(frozen=True, slots=True)
class RequestedPermissions:
    write_paths: tuple[WriteGrant, ...] = ()
    network_access: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "write_paths", tuple(self.write_paths))
        if not all(isinstance(grant, WriteGrant) for grant in self.write_paths):
            raise ValueError("write_paths must contain WriteGrant objects")
        if not isinstance(self.network_access, bool):
            raise ValueError("network_access must be a boolean")

    def as_dict(self) -> dict:
        return {
            "write_paths": [grant.as_dict() for grant in self.write_paths],
            "network_access": self.network_access,
        }


_METADATA_NAMES = (".git", ".agents", ".codex", ".aws")


def _read_pointer(path: Path, prefix: str = "") -> Path | None:
    """Read Git metadata without executing repository-configurable programs."""

    try:
        if path.stat().st_size > 16_384:
            return None
        value = path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        return None
    if prefix:
        if not value.startswith(prefix):
            return None
        value = value[len(prefix):].strip()
    if not value or "\n" in value or "\x00" in value:
        return None
    return normalize_path(path.parent, value)


def _metadata(roots: tuple[Path, ...]) -> tuple[tuple[Path, ...], tuple[Path, ...]]:
    """Protect logical metadata entries, actual Git dirs, hooks and config."""

    metadata: list[Path] = []
    git_dirs: list[Path] = []
    for root in roots:
        candidates = [root / name for name in _METADATA_NAMES]
        # File grants and cwd inside a repository must protect the enclosing
        # Git metadata too. Inspect files rather than invoking git/configured
        # helpers in the trusted parent process.
        for ancestor in (root, *root.parents):
            if ancestor.name in _METADATA_NAMES:
                candidates.append(ancestor)
            git_entry = ancestor / ".git"
            if git_entry.exists() or git_entry.is_symlink():
                candidates.append(git_entry)
                break
        for candidate in candidates:
            metadata.extend(_aliases(candidate))
            if candidate.name != ".git":
                continue
            if not candidate.is_file():
                git_dirs.append(candidate.resolve())
            elif candidate.is_file():
                target = _read_pointer(candidate, "gitdir:")
                if target is not None:
                    metadata.extend(_aliases(target))
                    git_dirs.append(target)
        # An additional root can be an actual worktree Git directory.
        for ancestor in (root, *root.parents):
            if (ancestor / "commondir").is_file() or (
                (ancestor / "HEAD").is_file() and (ancestor / "objects").is_dir()
            ):
                git_dirs.append(ancestor)
                metadata.extend(_aliases(ancestor))
                break
    protected: list[Path] = []
    for git_dir in tuple(git_dirs):
        common = _read_pointer(git_dir / "commondir")
        if common is not None:
            metadata.extend(_aliases(common))
            git_dirs.append(common)
    for git_dir in git_dirs:
        for name in ("hooks", "config", "config.worktree"):
            protected.extend(_aliases(git_dir / name))
    return _unique(metadata), _unique(protected)


def _runtime_roots() -> tuple[Path, ...]:
    roots = [Path(__file__).parent, Path(sys.prefix), Path(sys.base_prefix), Path(sys.executable)]
    # A writable import root could inject a new module into a later SDK import,
    # even if the currently imported package itself were protected. The manager
    # removes implicit cwd entries before snapshotting these explicit roots.
    roots.extend(Path(value) for value in sys.path if value)
    for module in tuple(sys.modules.values()):
        if module is None:
            continue
        attributes = vars(module)
        module_file = attributes.get("__file__")
        if isinstance(module_file, str):
            roots.append(Path(module_file))
        # Already loaded packages retain their own import paths even after a
        # launch-directory entry has been removed from sys.path.
        locations = attributes.get("__path__")
        if locations is None:
            locations = getattr(attributes.get("__spec__"), "submodule_search_locations", None)
        if locations is not None:
            roots.extend(Path(value) for value in locations if isinstance(value, str))
        # Editable installs can register source directories through import
        # finders rather than placing those directories on sys.path.
        name = attributes.get("__name__", "")
        if name.startswith("__editable__"):
            mapping = attributes.get("MAPPING", {})
            if isinstance(mapping, dict):
                roots.extend(Path(value) for value in mapping.values() if isinstance(value, str))
    # Avoid emitting hundreds of redundant rules for modules already covered
    # by the interpreter or site-packages root (and exhausting argv limits).
    minimal: list[Path] = []
    aliases = set(alias for root in roots for alias in _aliases(root))
    for root in sorted(aliases, key=lambda path: (len(path.parts), str(path))):
        if not any(_within(root, existing) for existing in minimal):
            minimal.append(root)
    return tuple(minimal)


@dataclass(frozen=True, slots=True)
class PermissionProfile:
    cwd: Path
    scratch: Path
    approval_policy: Literal["on-request", "untrusted", "never"]
    network_access: bool
    sandbox: Literal["workspace-write", "read-only"]
    writable_grants: tuple[WriteGrant, ...]
    additional_grants: tuple[WriteGrant, ...]
    read_denied_roots: tuple[Path, ...]
    immutable_write_roots: tuple[Path, ...]
    metadata_roots: tuple[Path, ...]

    @classmethod
    def create(
        cls,
        cwd: Path,
        scratch: Path,
        config: PermissionConfig,
        protected_paths: tuple[Path, ...] = (),
    ) -> "PermissionProfile":
        validate_write_anchor(cwd)
        validate_write_anchor(scratch)
        for root in config.writable_roots:
            raw = root.expanduser()
            validate_write_anchor(raw if raw.is_absolute() else cwd / raw)
        cwd, scratch = cwd.resolve(), scratch.resolve()
        directories = (cwd, *(normalize_path(cwd, root) for root in config.writable_roots))
        metadata, git_protected = _metadata(directories)
        home = Path.home()
        openai_auth_paths = [home / ".microdex" / "openai_auth.json"]
        # Auth overrides resolve in the parent process, which may have a
        # different cwd from this conversation.
        if override := os.environ.get("MICRODEX_OPENAI_AUTH_FILE"):
            openai_auth_paths.append(_absolute(override))
        credential_paths = [
            home / ".ssh", home / ".aws", home / ".microdex" / "auth.json",
            home / ".codex" / "auth.json", home / ".microdex" / "config.toml",
        ]
        if override := os.environ.get("MICRODEX_AUTH_FILE"):
            credential_paths.append(_absolute(override))
        for path in openai_auth_paths:
            # Token refresh holds a sidecar lock and atomically replaces a
            # private temporary file. Both must share the credential deny.
            credential_paths.extend(Path(str(path) + suffix) for suffix in ("", ".lock", ".tmp"))
        credential_paths.extend(root / ".aws" for root in directories)
        credential_paths.extend(
            path.expanduser() if path.expanduser().is_absolute() else cwd / path.expanduser()
            for path in config.deny_read
        )
        read_denied = _unique(alias for path in credential_paths for alias in _aliases(path))
        immutable = list(_runtime_roots()) + list(git_protected)
        for path in protected_paths:
            raw = Path(path).expanduser()
            aliases = _aliases(raw if raw.is_absolute() else cwd / raw)
            immutable.extend(aliases)
            for alias in aliases:
                for suffix in ("-wal", "-shm"):
                    immutable.extend(_aliases(Path(str(alias) + suffix)))
        # Only the private scratch directory is writable in read-only mode.
        grants = [WriteGrant(scratch, True)]
        if config.sandbox == "workspace-write":
            grants.insert(0, WriteGrant(cwd, True))
        grants.extend(WriteGrant(root, True) for root in directories[1:])
        return cls(
            cwd=cwd, scratch=scratch, approval_policy=config.approval_policy,
            network_access=config.network_access, sandbox=config.sandbox,
            writable_grants=tuple(grants), additional_grants=(),
            read_denied_roots=read_denied,
            immutable_write_roots=_unique(immutable), metadata_roots=metadata,
        )

    def can_read(self, path: Path | str) -> bool:
        path = Path(path).expanduser()
        if not path.is_absolute():
            path = self.cwd / path
        return not any(_within(alias, denied) for alias in _aliases(path) for denied in self.read_denied_roots)

    def can_write(self, path: Path | str) -> bool:
        path = Path(path).expanduser()
        if not path.is_absolute():
            path = self.cwd / path
        target = normalize_path(self.cwd, path)
        if not self.can_read(path):
            return False
        if any(_within(alias, root) for alias in _aliases(path) for root in self.immutable_write_roots):
            return False
        if not any(grant.covers(target) for grant in self.writable_grants):
            return False
        for metadata in self.metadata_roots:
            if _within(target, metadata) and not any(
                _within(grant.path, metadata) and grant.covers(target)
                for grant in self.additional_grants
            ):
                return False
        return True

    def with_additional(self, requested: RequestedPermissions) -> "PermissionProfile":
        grants: list[WriteGrant] = []
        for grant in requested.write_paths:
            validate_write_anchor(grant.path)
            path = normalize_path(self.cwd, grant.path)
            if path == Path("/"):
                raise PermissionDenied("a single-call grant cannot make the filesystem root writable")
            if not self.can_read(path) or any(_within(path, denied) for denied in self.immutable_write_roots):
                raise PermissionDenied(f"immutable protection cannot be expanded: {path}")
            if path.is_dir() and not grant.recursive:
                raise PermissionDenied(f"directory permissions must explicitly request recursive=true: {path}")
            grants.append(WriteGrant(path, grant.recursive))
        metadata, git_protected = _metadata(tuple(grant.path for grant in grants))
        for grant in grants:
            if any(_within(grant.path, protected) for protected in git_protected):
                raise PermissionDenied(f"Git hooks and configuration cannot be expanded: {grant.path}")
        return replace(
            self,
            writable_grants=(*self.writable_grants, *grants),
            additional_grants=(*self.additional_grants, *grants),
            network_access=self.network_access or requested.network_access,
            immutable_write_roots=_unique((*self.immutable_write_roots, *git_protected)),
            metadata_roots=_unique((*self.metadata_roots, *metadata)),
        )

    def summary(self) -> str:
        writes = ", ".join(str(g.path) + ("/**" if g.recursive else "") for g in self.writable_grants)
        denied = ", ".join(map(str, self.read_denied_roots))
        return (
            f"Sandbox: {self.sandbox}; approval policy: {self.approval_policy}. "
            f"Filesystem reads: all paths except denied roots [{denied}]. "
            f"Writable paths: [{writes}], excluding runtime/state, credentials and protected metadata. "
            f"IP network: {'enabled' if self.network_access else 'restricted'}; Unix sockets are not granted. "
            "Shell calls needing more authority must explicitly request with_additional_permissions "
            "and describe exact write_paths (path and recursive) or network_access with justification. "
            "Grants apply to one call only; require_escalated and fully unsandboxed execution are unavailable."
        )
