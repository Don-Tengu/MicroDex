"""Build one request, sample the model, and record the finished response."""

import json

from microdex.agent.state import HistoryMessage, ToolCallState, TurnState
from microdex.events import Emit
from microdex.schemas import ModelOutcome, Prompt
from microdex.responses import build_responses_input
from microdex.tools.registry import tool_specs

BASE_INSTRUCTIONS = """You are Microdex, a coding agent working in the user's repository.
Inspect the relevant code before changing it. Use the provided tools for
evidence, preserve unrelated behavior, and report what you actually verified.
Tool failures are observations: read the result, adjust, and continue."""


def build_prompt(state: TurnState) -> Prompt:
    """Translate checkpoint history into provider-specific request payloads."""

    instructions = BASE_INSTRUCTIONS
    project = state.get("instructions", "").strip()
    if project:
        instructions = f"{instructions}\n\nProject instructions:\n{project}"
    permissions = state.get("permission_summary", "").strip()
    if permissions:
        instructions = f"{instructions}\n\nRuntime permissions:\n{permissions}"

    messages: list[dict] = [{"role": "system", "content": instructions}]
    pending_reasoning: list[str] = []
    for item in state["history"]:
        role = item["role"]
        if role == "reasoning":
            text = reasoning_replay_text(item)
            if text:
                pending_reasoning.append(text)
            continue
        if role == "assistant":
            message: dict = {
                "role": "assistant",
                "content": item["content"],
            }
            if item["tool_calls"]:
                message["tool_calls"] = [
                    {
                        "id": call["id"],
                        "type": "function",
                        "function": {
                            "name": call["name"],
                            "arguments": json.dumps(
                                call["arguments"],
                                ensure_ascii=False,
                            ),
                        },
                    }
                    for call in item["tool_calls"]
                ]
            # Chat completions has no Reasoning item. Fold the sibling onto
            # this assistant message, which is the field xAI requires in
            # order to continue a tool turn.
            if pending_reasoning:
                message["reasoning_content"] = "\n".join(pending_reasoning)
                pending_reasoning = []
            messages.append(message)
        elif role == "tool":
            pending_reasoning = []
            messages.append(
                {
                    "role": "tool",
                    "content": item["content"],
                    "tool_call_id": item["tool_call_id"],
                }
            )
        else:
            pending_reasoning = []
            messages.append({"role": "user", "content": item["content"]})

    return Prompt(
        messages=complete_interrupted_calls(messages),
        tools=tool_specs(),
        instructions=instructions,
        responses_input=build_responses_input(state["history"]),
    )


def complete_interrupted_calls(messages: list[dict]) -> list[dict]:
    """Make interrupted checkpoint batches replayable without rerunning tools.

    A sample can be checkpointed before its batch returns. If that turn is
    cancelled, the next user item must follow results for every pending call.
    These observations describe unknown outcomes rather than claiming that
    previously started operations had no side effects.
    """

    output: list[dict] = []
    pending: list[str] = []

    def finish_pending() -> None:
        for call_id in pending:
            output.append(
                {
                    "role": "tool",
                    "tool_call_id": call_id,
                    "content": (
                        "tool_result_unavailable: the previous execution was "
                        "interrupted or its batch result was not recorded. "
                        "Side effects may already have occurred. Inspect current "
                        "state before retrying; no automatic retry was performed."
                    ),
                }
            )
        pending.clear()

    for message in messages:
        if message["role"] == "tool":
            call_id = message["tool_call_id"]
            if call_id in pending:
                pending.remove(call_id)
            output.append(message)
            continue
        finish_pending()
        output.append(message)
        if message["role"] == "assistant":
            pending.extend(call["id"] for call in message.get("tool_calls", []))
    finish_pending()
    return output


def reasoning_replay_text(item: HistoryMessage) -> str:
    """Text Codex would send back from summary parts and ReasoningText.

    `encrypted_content` stays on the stored item. This chat client does not
    receive that blob from the provider, and the chat schema replays text.
    """

    parts = [
        part
        for part in (item.get("summary", ""), item.get("raw_content", ""))
        if part
    ]
    return "\n".join(parts)


def record_model_outcome(state: TurnState, outcome: ModelOutcome) -> dict:
    """Append reasoning, then the assistant message, and queue its tool batch.

    A reasoning item does not by itself ask for another sample. Only tool
    calls do, matching Codex `handle_output_item_done`.
    """

    del state
    calls = [call.model_dump() for call in outcome.tool_calls]
    history: list[HistoryMessage] = []
    reasoning = reasoning_message(outcome)
    if reasoning is not None:
        history.append(reasoning)
    assistant = assistant_message(outcome.text, calls)
    if outcome.response_items:
        assistant["response_items"] = outcome.response_items
    history.append(assistant)
    return {
        "history": history,
        "pending_calls": calls,
        "needs_follow_up": bool(calls),
        "terminal_error": "",
    }


def reasoning_message(outcome: ModelOutcome) -> HistoryMessage | None:
    if not (outcome.summary or outcome.raw_content or outcome.encrypted_content):
        return None
    message = assistant_message("", [])
    message["role"] = "reasoning"
    if outcome.summary:
        message["summary"] = outcome.summary
    if outcome.raw_content:
        message["raw_content"] = outcome.raw_content
    if outcome.encrypted_content:
        message["encrypted_content"] = outcome.encrypted_content
    return message


def assistant_message(content: str, tool_calls: list[ToolCallState]) -> HistoryMessage:
    return {
        "role": "assistant",
        "content": content,
        "tool_call_id": "",
        "tool_calls": tool_calls,
    }


def sample_node(state: TurnState, model_client, emit: Emit) -> dict:
    prompt = build_prompt(state)
    outcome = model_client.complete(prompt, emit)
    return record_model_outcome(state, outcome)
