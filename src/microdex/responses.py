"""ChatGPT OAuth Responses transport and lossless conversation replay.

The runtime still receives one ModelOutcome. This adapter translates the
existing tool protocol and keeps complete output items for the next sample.
"""

import json
from copy import deepcopy
from typing import Any

from openai import APIStatusError, AuthenticationError, DefaultHttpxClient, OpenAI

from microdex import openai_oauth
from microdex.agent.state import HistoryMessage
from microdex.events import (
    Emit,
    agent_message_content_delta,
    reasoning_content_delta,
    reasoning_raw_content_delta,
)
from microdex.schemas import ModelOutcome, Prompt, ToolCall

CHATGPT_BASE_URL = "https://chatgpt.com/backend-api/codex"
# The bundled Codex model catalog lists this model first by priority.
DEFAULT_OAUTH_MODEL = "gpt-6.1-sol"


def build_responses_input(history: list[HistoryMessage]) -> list[dict[str, Any]]:
    """Replay output items exactly and close interrupted tool-call batches."""

    output: list[dict[str, Any]] = []
    pending: list[str] = []
    reasoning: list[dict[str, Any]] = []

    def close_pending() -> None:
        for call_id in pending:
            output.append(
                {
                    "type": "function_call_output",
                    "call_id": call_id,
                    "output": (
                        "tool_result_unavailable: the previous execution was "
                        "interrupted or its batch result was not recorded. "
                        "Side effects may already have occurred. Inspect current "
                        "state before retrying; no automatic retry was performed."
                    ),
                }
            )
        pending.clear()

    for item in history:
        role = item["role"]
        if role == "reasoning":
            # New Responses turns keep the complete reasoning item on the
            # assistant sibling. Only legacy encrypted items need reconstruction.
            if item.get("encrypted_content"):
                summary = item.get("summary", "")
                reasoning.append(
                    {
                        "type": "reasoning",
                        "summary": (
                            [{"type": "summary_text", "text": summary}]
                            if summary else []
                        ),
                        "encrypted_content": item["encrypted_content"],
                    }
                )
            continue
        if role == "tool":
            call_id = item["tool_call_id"]
            if call_id in pending:
                pending.remove(call_id)
            output.append(
                {
                    "type": "function_call_output",
                    "call_id": call_id,
                    "output": item["content"],
                }
            )
            reasoning.clear()
            continue

        close_pending()
        if role == "assistant":
            saved = item.get("response_items")
            if saved:
                output.extend(deepcopy(saved))
            else:
                output.extend(reasoning)
                if item["content"]:
                    output.append(
                        {"role": "assistant", "content": item["content"]}
                    )
                for call in item["tool_calls"]:
                    output.append(
                        {
                            "type": "function_call",
                            "call_id": call["id"],
                            "name": call["name"],
                            "arguments": json.dumps(
                                call["arguments"], ensure_ascii=False
                            ),
                        }
                    )
            pending.extend(call["id"] for call in item["tool_calls"])
        else:
            output.append({"role": "user", "content": item["content"]})
        reasoning.clear()
    close_pending()
    return output


def _response_tools(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {"type": "function", **tool["function"], "strict": False}
        for tool in tools
    ]


def _outcome(items: list[dict[str, Any]]) -> ModelOutcome:
    text: list[str] = []
    summary: list[str] = []
    raw: list[str] = []
    encrypted: list[str] = []
    calls: list[ToolCall] = []
    for item in items:
        kind = item.get("type")
        if kind == "message":
            for part in item.get("content", []):
                if part.get("type") == "output_text":
                    text.append(part.get("text", ""))
                elif part.get("type") == "refusal":
                    text.append(part.get("refusal", ""))
        elif kind == "reasoning":
            summary.extend(
                part["text"] for part in item.get("summary", [])
                if isinstance(part.get("text"), str)
            )
            raw.extend(
                part["text"] for part in item.get("content", [])
                if isinstance(part.get("text"), str)
            )
            if item.get("encrypted_content"):
                encrypted.append(item["encrypted_content"])
        elif kind == "function_call":
            call_id, name = item.get("call_id"), item.get("name")
            if not isinstance(call_id, str) or not isinstance(name, str):
                raise RuntimeError("OpenAI returned a tool call without an id or name.")
            try:
                arguments = json.loads(item.get("arguments") or "{}")
            except (TypeError, json.JSONDecodeError) as exc:
                raise RuntimeError(f"OpenAI tool {name} arguments are not JSON.") from exc
            if not isinstance(arguments, dict):
                raise RuntimeError(f"OpenAI tool {name} arguments must be an object.")
            calls.append(ToolCall(id=call_id, name=name, arguments=arguments))
    return ModelOutcome(
        text="".join(text),
        tool_calls=calls,
        summary="\n".join(summary),
        raw_content="\n".join(raw),
        # This legacy convenience field is not used for Responses replay.
        # Each opaque blob remains separate in the complete response_items.
        encrypted_content=encrypted[0] if encrypted else "",
        response_items=items,
    )


def _stream_outcome(stream, emit: Emit) -> ModelOutcome:
    items: dict[int, dict[str, Any]] = {}
    streamed_text: list[str] = []
    streamed_summary: list[str] = []
    streamed_raw: list[str] = []
    completed = False
    final_items: list[dict[str, Any]] | None = None
    with stream:
        for event in stream:
            data = event.model_dump(mode="json", exclude_none=True)
            kind = data.get("type", "")
            delta = data.get("delta")
            if kind == "response.output_text.delta" and isinstance(delta, str):
                streamed_text.append(delta)
                emit(agent_message_content_delta(delta))
            elif kind == "response.reasoning_summary_text.delta" and isinstance(delta, str):
                streamed_summary.append(delta)
                emit(reasoning_content_delta(delta))
            elif kind == "response.reasoning_text.delta" and isinstance(delta, str):
                streamed_raw.append(delta)
                emit(reasoning_raw_content_delta(delta))
            elif kind == "response.output_item.done":
                item = data.get("item")
                if isinstance(item, dict):
                    items[data.get("output_index", len(items))] = item
            elif kind == "response.completed":
                response = data.get("response", {})
                if isinstance(response.get("output"), list):
                    final_items = response["output"]
                completed = True
                break
            elif kind in {"response.failed", "response.incomplete", "error"}:
                response = data.get("response") or data
                error = response.get("error") or response.get("incomplete_details") or {}
                message = error.get("message") or error.get("reason") or data.get("message")
                raise RuntimeError(f"OpenAI Responses failed: {message or kind}")
    if not completed:
        raise RuntimeError("OpenAI Responses stream ended before response.completed.")
    # Some compatible backends omit completed.output or send an empty array.
    # Output-item events are authoritative and must survive that omission.
    complete_items = {i: item for i, item in enumerate(final_items or [])}
    complete_items.update(items)
    outcome = _outcome([complete_items[i] for i in sorted(complete_items)])
    # A provider may send completed items without text deltas (for example a
    # refusal). Emit only a missing suffix, never duplicate streamed content.
    for final, streamed, event_factory in (
        (outcome.text, streamed_text, agent_message_content_delta),
        (outcome.summary, streamed_summary, reasoning_content_delta),
        (outcome.raw_content, streamed_raw, reasoning_raw_content_delta),
    ):
        prefix = "".join(streamed)
        if final.startswith(prefix) and len(final) > len(prefix):
            emit(event_factory(final[len(prefix):]))
    return outcome


def complete_oauth(prompt: Prompt, model: str, emit: Emit) -> ModelOutcome:
    """Refresh before dispatch and retry one rejected, unstarted request."""

    auth = openai_oauth.current_auth()
    for attempt in range(2):
        with OpenAI(
            api_key=auth.access_token,
            base_url=CHATGPT_BASE_URL,
            default_headers={
                "ChatGPT-Account-ID": auth.account_id,
                "originator": "microdex",
            },
            timeout=180.0,
            max_retries=0,
            http_client=DefaultHttpxClient(follow_redirects=False),
        ) as client:
            try:
                stream = client.responses.create(
                    model=model,
                    instructions=prompt.instructions,
                    input=prompt.responses_input,
                    tools=_response_tools(prompt.tools),
                    tool_choice="auto",
                    parallel_tool_calls=True,
                    reasoning={"summary": "auto"},
                    include=["reasoning.encrypted_content"],
                    store=False,
                    stream=True,
                )
            except AuthenticationError as exc:
                if attempt:
                    raise RuntimeError(
                        "OpenAI login was rejected after refreshing. "
                        "Run `microdex login --provider openai` again."
                    ) from exc
                auth = openai_oauth.current_auth(
                    force_refresh=True,
                    rejected_access_token=auth.access_token,
                )
                continue
            except APIStatusError as exc:
                raise RuntimeError(
                    f"OpenAI Responses request failed (HTTP {exc.status_code}): "
                    f"{exc.message}"
                ) from exc
            # Never retry after the server has accepted a streaming response:
            # text might already be visible and tool execution must not duplicate.
            return _stream_outcome(stream, emit)
    raise RuntimeError("OpenAI authentication could not be refreshed.")
