"""Advertise tools and batching metadata, without a host execution fallback.

The Session-owned ToolOrchestrator validates and dispatches every live call.
"""

from microdex.agent.state import ToolCallState, ToolResult
from microdex.schemas import (
    ApplyPatchArgs,
    ExecCommandArgs,
    ReadFileArgs,
    RgArgs,
)

_SPECS = (
    (
        "read_file",
        "Read a UTF-8 text file within the effective sandbox read permissions. "
        "`path` may be absolute or relative to the working directory.",
        ReadFileArgs,
    ),
    (
        "rg",
        "Search files with ripgrep. `path` defaults to the working directory. "
        "No match is a normal empty result, not a failure.",
        RgArgs,
    ),
    (
        "apply_patch",
        "Create, update, or delete files. `patch` uses the Codex apply_patch "
        'grammar, wrapped in JSON as {"patch": "..."}.',
        ApplyPatchArgs,
    ),
    (
        "exec_command",
        "Run one shell command and wait for it to finish. "
        "The tool applies its own timeout, output cap and OS sandbox. "
        "Use with_additional_permissions and a justification to request "
        "single-call write paths or outbound IP network access.",
        ExecCommandArgs,
    ),
)

# Only side-effect-free tools may share a worker batch. Mutating tools are
# barriers because model call order may encode a dependency.
_PARALLEL_SAFE = frozenset({"read_file", "rg"})
_REQUIRES_APPROVAL = frozenset({"apply_patch", "exec_command"})


def tool_specs() -> list[dict]:
    """OpenAI chat-completions tool list. Include this in every prompt."""

    return [
        {
            "type": "function",
            "function": {
                "name": name,
                "description": description,
                "parameters": model.model_json_schema(),
            },
        }
        for name, description, model in _SPECS
    ]


def tool_names() -> list[str]:
    return [name for name, _, _ in _SPECS]


def is_parallel_safe(name: str) -> bool:
    return name in _PARALLEL_SAFE


def requires_approval(name: str) -> bool:
    """Identify operations covered by the untrusted approval policy."""

    return name in _REQUIRES_APPROVAL


def execute_tool(call: ToolCallState, cwd: str) -> ToolResult:
    """Fail closed for callers bypassing the runtime-owned tool orchestrator."""

    del call, cwd
    return {
        "ok": False,
        "output": "tool_runtime_required: execute tools through an active MicrodexThread",
    }
