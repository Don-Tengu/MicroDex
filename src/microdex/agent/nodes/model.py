"""Build one request, sample the model, and record the finished response."""

import json

from microdex.agent.state import HistoryMessage, ToolCallState, TurnState
from microdex.events import Emit
from microdex.schemas import ModelOutcome, Prompt
from microdex.tools.registry import tool_specs

BASE_INSTRUCTIONS = """You are Microdex, a coding agent working in the user's repository.
Inspect the relevant code before changing it. Use the provided tools for
evidence, preserve unrelated behavior, and report what you actually verified.
Tool failures are observations: read the result, adjust, and continue."""


def build_prompt(state: TurnState) -> Prompt:
    """Translate checkpoint history into one chat-completions request."""

    instructions = BASE_INSTRUCTIONS
    project = state.get("instructions", "").strip()
    if project:
        instructions = f"{instructions}\n\nProject instructions:\n{project}"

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

    return Prompt(messages=messages, tools=tool_specs())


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
    history.append(assistant_message(outcome.text, calls))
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
