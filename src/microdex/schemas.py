"""Objects that cross the model boundary.

Inside the graph, state stays a plain dict. Pydantic is used where JSON from
the model enters, and for the arguments of a tool call.
"""

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class ToolCall(BaseModel):
    id: str
    name: str
    arguments: dict[str, Any] = Field(default_factory=dict)


class ModelOutcome(BaseModel):
    """One finished model response. Tokens are streamed separately.

    Codex does not keep this as one struct. `run_sampling_request` accumulates
    `ResponseItem`s, and `SamplingRequestResult` only records whether the turn
    needs another sample. This object is those facts the graph needs: the
    assistant text, the tool calls, and the reasoning item.

    `summary` is Codex `Reasoning.summary`. `raw_content` is
    `ReasoningText`. `encrypted_content` is the opaque continuity blob.
    Chat completions usually fill only `summary`, from `reasoning_content`.
    Responses keeps its complete output in `response_items` for lossless replay.
    Reasoning does not make the turn continue; only tool calls do.
    """

    text: str = ""
    tool_calls: list[ToolCall] = Field(default_factory=list)
    summary: str = ""
    raw_content: str = ""
    encrypted_content: str = ""
    response_items: list[dict[str, Any]] = Field(default_factory=list)


class Prompt(BaseModel):
    """Payload of one model call. Codex: `Prompt` in `core/src/client_common.rs`.

    Chat providers use `messages`; ChatGPT OAuth uses Responses `input`.
    Both are assembled deterministically from the same checkpoint history.
    """

    messages: list[dict[str, Any]]
    tools: list[dict[str, Any]]
    instructions: str = ""
    responses_input: list[dict[str, Any]] = Field(default_factory=list)


class ReadFileArgs(BaseModel):
    path: str


class RgArgs(BaseModel):
    pattern: str
    path: str = ""
    glob: str = ""


class ApplyPatchArgs(BaseModel):
    """`patch` is the Codex freeform grammar, not a unified diff.

    Grammar: `codex-rs/core/assets/tools/apply_patch.lark` under `~/Code/codex`.
    Phase 1 exercises Add File, Delete File, and one Update File hunk.
    """

    patch: str


class WritePathArgs(BaseModel):
    """An explicit single-file or directory-subtree write grant."""

    model_config = ConfigDict(extra="forbid")

    path: str = Field(min_length=1)
    recursive: bool = False


class AdditionalPermissionsArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    write_paths: list[WritePathArgs] = Field(default_factory=list)
    network_access: bool = False


class ExecCommandArgs(BaseModel):
    """One command, optionally requesting a single sandboxed permission grant."""

    model_config = ConfigDict(extra="forbid")

    cmd: str
    workdir: str = ""
    sandbox_permissions: Literal["use_default", "with_additional_permissions"] = (
        "use_default"
    )
    additional_permissions: AdditionalPermissionsArgs = Field(
        default_factory=AdditionalPermissionsArgs
    )
    justification: str = ""

    @model_validator(mode="after")
    def validate_permission_request(self) -> "ExecCommandArgs":
        additional = self.additional_permissions
        requested = bool(additional.write_paths or additional.network_access)
        if self.sandbox_permissions == "use_default":
            if requested:
                raise ValueError(
                    "additional_permissions requires sandbox_permissions="
                    "with_additional_permissions"
                )
        elif not requested or not self.justification.strip():
            raise ValueError(
                "with_additional_permissions requires a nonempty permission "
                "request and justification"
            )
        return self


class UnknownTool(ValueError):
    def __init__(self, name: str) -> None:
        self.name = name
        super().__init__(name)


_ARG_MODELS = {
    "read_file": ReadFileArgs,
    "rg": RgArgs,
    "apply_patch": ApplyPatchArgs,
    "exec_command": ExecCommandArgs,
}


def parse_arguments(call: dict) -> BaseModel:
    """Validate `call["arguments"]` for a phase-1 tool.

    `execute_tool` should catch `UnknownTool` and `ValidationError` and return
    `ok=False`. A bad argument is something the model can correct on the next
    sample. It is not a crash of the graph.
    """

    name = call.get("name", "")
    model = _ARG_MODELS.get(name)
    if model is None:
        raise UnknownTool(str(name))
    return model.model_validate(call.get("arguments") or {})
