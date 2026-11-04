"""Events the model node and the tool node push while a run is in flight.

The CLI prints `stream_mode="custom"`. The finished model message is still
what the next node reads. A later node must not be the thing that reveals
tokens.

Text uses Codex's UI event name, `AgentMessageContentDelta`
(`protocol/src/protocol.rs`). Tool start and end stay generic. Codex emits
`ExecCommandBegin` or `PatchApplyBegin` per tool, and one name would not
cover `read_file` and `rg`.
"""

from collections.abc import Callable
from typing import Any, Literal, NotRequired, TypedDict

from langgraph.config import get_stream_writer

from microdex.agent.state import ToolCallState, ToolResult


class StreamEvent(TypedDict):
    kind: Literal[
        "agent_message_content_delta",
        "reasoning_content_delta",
        "reasoning_raw_content_delta",
        "tool_start",
        "tool_end",
    ]
    text: str
    tool_name: str
    tool_call_id: str
    ok: bool
    tool_arguments: NotRequired[dict[str, Any]]


Emit = Callable[[StreamEvent], None]


def agent_message_content_delta(text: str) -> StreamEvent:
    return {
        "kind": "agent_message_content_delta",
        "text": text,
        "tool_name": "",
        "tool_call_id": "",
        "ok": True,
    }


def reasoning_content_delta(text: str) -> StreamEvent:
    """Public reasoning summary. Codex: `ReasoningContentDelta`."""

    return {
        "kind": "reasoning_content_delta",
        "text": text,
        "tool_name": "",
        "tool_call_id": "",
        "ok": True,
    }


def reasoning_raw_content_delta(text: str) -> StreamEvent:
    """Raw chain of thought. Codex: `ReasoningRawContentDelta`.

    Clients hide this unless they opt in. It is still stored on the
    reasoning item and sent back on the next request.
    """

    return {
        "kind": "reasoning_raw_content_delta",
        "text": text,
        "tool_name": "",
        "tool_call_id": "",
        "ok": True,
    }


def tool_start(call: ToolCallState) -> StreamEvent:
    return {
        "kind": "tool_start",
        "text": "",
        "tool_name": call["name"],
        "tool_call_id": call["id"],
        "ok": True,
        "tool_arguments": dict(call["arguments"]),
    }


def tool_end(call: ToolCallState, result: ToolResult) -> StreamEvent:
    """`text` is the tool output. The CLI prints only the name and status."""

    return {
        "kind": "tool_end",
        "text": result["output"],
        "tool_name": call["name"],
        "tool_call_id": call["id"],
        "ok": result["ok"],
        "tool_arguments": dict(call["arguments"]),
    }


def emit(event: StreamEvent) -> None:
    """Push one event to the active graph run's custom stream."""

    get_stream_writer()(event)
