"""Evaluate authority, obtain one decision and run every tool inside Seatbelt."""

from copy import deepcopy
from dataclasses import dataclass
import json
import os
from pathlib import Path
import shutil
import sys
from typing import Any

from pydantic import ValidationError

from microdex import constants
from microdex.agent.state import ToolCallState, ToolResult
from microdex.permissions import (
    PermissionDenied,
    PermissionProfile,
    RequestedPermissions,
    WriteGrant,
    normalize_path,
    validate_write_anchor,
)
from microdex.runtime.approval import ApprovalBroker, ApprovalOutcome
from microdex.runtime.execution import (
    ToolExecutionAborted,
    TurnExecutionContext,
    run_process,
)
from microdex.sandboxing.seatbelt import SandboxUnavailable, SeatbeltBackend
from microdex.schemas import ApplyPatchArgs, ExecCommandArgs, ReadFileArgs, RgArgs, UnknownTool, parse_arguments
from microdex.tools.patch import _parse_patch
from microdex.tools.search import search_argv
from microdex.tools.shell import shell_argv


@dataclass(frozen=True, slots=True)
class ExecutionPlan:
    """Immutable launch details; approval never accepts replacement parameters."""

    argv: tuple[str, ...]
    cwd: Path
    profile: PermissionProfile
    requested: RequestedPermissions
    stdin: bytes | None = None
    worker_protocol: bool = False


def tool_environment(profile: PermissionProfile) -> dict[str, str]:
    """Construct a small environment instead of inheriting process credentials."""

    names = {"PATH", "HOME", "USER", "LOGNAME", "LANG", "TZ", "TERM"}
    env = {
        key: value
        for key, value in os.environ.items()
        if key in names or key in {"LC_ALL", "LC_CTYPE", "LC_MESSAGES", "LC_COLLATE", "LC_NUMERIC", "LC_TIME"}
    }
    env.setdefault("PATH", "/usr/bin:/bin:/usr/sbin:/sbin")
    env["TMPDIR"] = str(profile.scratch)
    env["TMP"] = str(profile.scratch)
    env["TEMP"] = str(profile.scratch)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


class ToolOrchestrator:
    """Runtime boundary shared by all model-facing tools in one Session."""

    def __init__(
        self,
        profile: PermissionProfile,
        approval_broker: ApprovalBroker,
        *,
        backend: SeatbeltBackend | None = None,
    ) -> None:
        self.profile = profile
        self.approval_broker = approval_broker
        self.backend = backend if backend is not None else SeatbeltBackend()

    def execute(self, call: ToolCallState, context: TurnExecutionContext) -> ToolResult:
        context.check_cancelled()
        try:
            # Model arguments, plans and UI details must not share mutable input.
            call = deepcopy(call)
            parsed = parse_arguments(call)
            self.backend.check_available()
            env = tool_environment(self.profile)
            plan = self._plan(call, parsed, env)
            requested = bool(plan.requested.write_paths or plan.requested.network_access)
            mutating = call["name"] in {"apply_patch", "exec_command"}
            needs_approval = requested or (
                self.profile.approval_policy == "untrusted" and mutating
            )
            if needs_approval:
                if self.profile.approval_policy == "never":
                    return {
                        "ok": False,
                        "output": "permission_denied: the never approval policy forbids this permission request",
                    }
                context.check_cancelled()
                reason = (
                    parsed.justification.strip()
                    if isinstance(parsed, ExecCommandArgs) and parsed.justification.strip()
                    else "Approve the displayed operation and its exact single-call permission extension."
                )
                if isinstance(parsed, ApplyPatchArgs) and any(
                    grant.recursive for grant in plan.requested.write_paths
                ):
                    reason += " New parent directories require the displayed directory-subtree write grants."
                outcome = self.approval_broker.request(
                    call,
                    context.turn_id,
                    requested_permissions=plan.requested.as_dict(),
                    reason=reason,
                    cwd=str(plan.cwd),
                    context=context,
                )
                context.check_cancelled()
                if outcome is ApprovalOutcome.ABORTED:
                    raise ToolExecutionAborted("tool approval was aborted")
                if outcome is not ApprovalOutcome.APPROVED:
                    reason = (
                        "approval_unavailable: this client cannot prompt for tool approval"
                        if not self.approval_broker.can_prompt_approval
                        else "permission_denied: user declined tool execution"
                    )
                    return {"ok": False, "output": reason}
            context.check_cancelled()
            argv = self.backend.prepare(plan.profile, list(plan.argv), plan.cwd, env)
            output = run_process(
                context,
                argv,
                cwd=plan.cwd,
                env=env,
                input_data=plan.stdin,
                # JSON may escape each retained worker-output byte six times.
                output_limit=(constants.EXEC_OUTPUT_CAP_BYTES * 6 + 8192)
                if plan.worker_protocol else None,
            )
            if output.timed_out:
                return {
                    "ok": False,
                    "output": output.text + f"\ncommand timed out (timeout {constants.EXEC_TIMEOUT_SECONDS} seconds)",
                }
            if plan.worker_protocol:
                if output.returncode != 0 or output.truncated:
                    return {
                        "ok": False,
                        "output": "sandbox_execution_failed: " + output.text,
                    }
                try:
                    result: Any = json.loads(output.stdout)
                except (UnicodeError, json.JSONDecodeError) as exc:
                    return {"ok": False, "output": f"worker_protocol_error: {exc}; {output.text}"}
                if not isinstance(result, dict) or type(result.get("ok")) is not bool or not isinstance(result.get("output"), str):
                    return {"ok": False, "output": "worker_protocol_error: invalid tool result"}
                return {"ok": result["ok"], "output": result["output"]}
            success = output.returncode == 0 or (call["name"] == "rg" and output.returncode == 1)
            text = output.text
            if not success:
                text = (text or f"command exited with status {output.returncode}") + (
                    "\nExecution retained its sandbox. If extra authority is needed, "
                    "make a new explicit with_additional_permissions request; there is no automatic retry."
                )
            return {"ok": success, "output": text}
        except ToolExecutionAborted:
            raise
        except UnknownTool as exc:
            return {"ok": False, "output": f"unknown tool: {exc.name}"}
        except ValidationError as exc:
            return {"ok": False, "output": str(exc)}
        except PermissionDenied as exc:
            return {"ok": False, "output": f"permission_denied: {exc}"}
        except SandboxUnavailable as exc:
            return {"ok": False, "output": f"sandbox_unavailable: {exc}"}
        except Exception as exc:
            return {"ok": False, "output": f"{type(exc).__name__}: {exc}"}

    def _plan(self, call: ToolCallState, parsed: Any, env: dict[str, str]) -> ExecutionPlan:
        cwd = self.profile.cwd
        requested = RequestedPermissions()
        stdin = None
        worker_protocol = False
        if isinstance(parsed, ExecCommandArgs):
            cwd = normalize_path(cwd, parsed.workdir) if parsed.workdir else cwd
            self._require_read(cwd)
            if not cwd.is_dir():
                raise ValueError(f"not a directory: {cwd}")
            additional = parsed.additional_permissions
            requested = RequestedPermissions(
                write_paths=tuple(self._write_grant(cwd, grant.path, grant.recursive) for grant in additional.write_paths),
                network_access=additional.network_access,
            )
            argv = shell_argv(parsed.cmd)
        elif isinstance(parsed, RgArgs):
            target = normalize_path(cwd, parsed.path or ".")
            self._require_read(target)
            argv = search_argv(parsed, str(cwd))
            executable = shutil.which(argv[0], path=env["PATH"])
            if executable is None:
                raise FileNotFoundError("ripgrep executable was not found in PATH")
            argv[0] = str(Path(executable).absolute())
        elif isinstance(parsed, (ReadFileArgs, ApplyPatchArgs)):
            arguments: dict[str, Any]
            if isinstance(parsed, ReadFileArgs):
                target = normalize_path(cwd, parsed.path)
                self._require_read(target)
                arguments = {"path": str(target)}
            else:
                changes = _parse_patch(parsed.patch)
                targets = []
                for change in changes:
                    raw_path = Path(change.path).expanduser()
                    validate_write_anchor(raw_path if raw_path.is_absolute() else cwd / raw_path)
                    targets.append((change, normalize_path(cwd, change.path)))
                missing: list[WriteGrant] = []
                for _, target in targets:
                    self._require_read(target)
                    if not self.profile.can_write(target):
                        grant = self._patch_grant(target)
                        if grant not in missing:
                            missing.append(grant)
                requested = RequestedPermissions(write_paths=tuple(missing))
                headers = {"add": "Add", "delete": "Delete", "update": "Update"}
                patch = ["*** Begin Patch"]
                for change, target in targets:
                    patch.append(f"*** {headers[change.kind]} File: {target}")
                    patch.extend(change.body)
                patch.append("*** End Patch")
                arguments = {"patch": "\n".join(patch)}
            argv = [sys.executable, "-I", "-S", str(Path(__file__).with_name("worker.py").resolve())]
            stdin = json.dumps({"name": call["name"], "arguments": arguments, "cwd": str(cwd)}, ensure_ascii=False).encode("utf-8")
            worker_protocol = True
        else:
            raise UnknownTool(call["name"])
        # Validate immutable restrictions before showing a user an impossible grant.
        effective = self.profile.with_additional(requested)
        return ExecutionPlan(tuple(argv), cwd, effective, requested, stdin, worker_protocol)

    def _require_read(self, path: Path) -> None:
        if not self.profile.can_read(path):
            raise PermissionDenied(f"reading this path is forbidden: {path}")

    @staticmethod
    def _write_grant(cwd: Path, value: str, recursive: bool) -> WriteGrant:
        raw = Path(value).expanduser()
        validate_write_anchor(raw if raw.is_absolute() else cwd / raw)
        return WriteGrant(normalize_path(cwd, value), recursive)

    @staticmethod
    def _patch_grant(target: Path) -> WriteGrant:
        # Creating missing parent directories needs an explicitly displayed
        # subtree grant, not an undisclosed widening of a single-file grant.
        missing_parent = target.parent
        if missing_parent.exists():
            return WriteGrant(target)
        while not missing_parent.parent.exists():
            missing_parent = missing_parent.parent
        return WriteGrant(missing_parent, recursive=True)
