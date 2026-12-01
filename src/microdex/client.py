"""Who produces the next model message.

The graph calls `complete` and does not care whether the answer is scripted
or comes from the network. The `Prompt` is built in `microdex.agent.nodes.model`.

`ModelClient` is the live caller. Codex's struct of the same name lives in
`codex-rs/core/src/client.rs` and its `stream` method yields `ResponseEvent`s.
API keys use Chat Completions; ChatGPT OAuth uses the Responses transport.
`ScriptedModelClient` is a test double. Codex has no counterpart.
"""

import json
import os
from collections.abc import Mapping

from openai import OpenAI
from pydantic import BaseModel

from microdex.events import (
    Emit,
    agent_message_content_delta,
    reasoning_content_delta,
    reasoning_raw_content_delta,
)
from microdex.oauth import resolve_api_key
from microdex import openai_oauth
from microdex.responses import DEFAULT_OAUTH_MODEL, complete_oauth
from microdex.schemas import ModelOutcome, Prompt, ToolCall


class ScriptedModelClient:
    """Pop the next scripted outcome. Tests use this. No network."""

    def __init__(self, script: list[ModelOutcome]) -> None:
        self._script = list(script)

    def complete(self, prompt: Prompt, emit: Emit) -> ModelOutcome:
        del prompt
        if not self._script:
            raise RuntimeError("ScriptedModelClient ran out of outcomes")
        outcome = self._script.pop(0)
        if outcome.summary:
            emit(reasoning_content_delta(outcome.summary))
        if outcome.raw_content:
            emit(reasoning_raw_content_delta(outcome.raw_content))
        if outcome.text:
            emit(agent_message_content_delta(outcome.text))
        return outcome


class _ToolAcc(BaseModel):
    id: str = ""
    name: str = ""
    arguments: str = ""


def delta_string(delta: object, name: str) -> str:
    """Read one string field, including a Pydantic extra such as reasoning_content."""

    value = getattr(delta, name, None)
    if isinstance(value, str) and value:
        return value
    extra = getattr(delta, "model_extra", None)
    if isinstance(extra, dict):
        nested = extra.get(name)
        if isinstance(nested, str) and nested:
            return nested
    return ""


def fold_chat_delta(
    parts: list[str],
    tools: dict[int, _ToolAcc],
    delta: object,
    reasoning: list[str] | None = None,
    raw: list[str] | None = None,
    encrypted: list[str] | None = None,
) -> str:
    """Merge one chat-completions stream delta. Return the new answer text.

    `reasoning_content` is the public summary Codex stores as
    `Reasoning.summary`. It is not assistant text. A separate raw field is
    kept only when a provider sends one. Chat completions from xAI do not.
    """

    content = getattr(delta, "content", None)
    new_text = content if isinstance(content, str) else ""
    if new_text:
        parts.append(new_text)
    thought = delta_string(delta, "reasoning_content")
    if thought and reasoning is not None:
        reasoning.append(thought)
    # Do not treat `reasoning` as raw thought. Some gateways alias it to the
    # same public summary already captured as `reasoning_content`.
    private = delta_string(delta, "reasoning_text")
    if private and raw is not None:
        raw.append(private)
    blob = delta_string(delta, "encrypted_content")
    if blob and encrypted is not None:
        encrypted.append(blob)
    for call in getattr(delta, "tool_calls", None) or []:
        acc = tools.setdefault(call.index, _ToolAcc())
        if call.id:
            acc.id += call.id
        function = call.function
        if function is None:
            continue
        if function.name:
            acc.name += function.name
        if function.arguments:
            acc.arguments += function.arguments
    return new_text


def finish_outcome(
    parts: list[str],
    tools: Mapping[int, _ToolAcc],
    *,
    summary: str = "",
    raw_content: str = "",
    encrypted_content: str = "",
) -> ModelOutcome:
    """Parse accumulated tool-call argument strings into one outcome."""

    calls: list[ToolCall] = []
    for index in sorted(tools):
        acc = tools[index]
        raw = acc.arguments or "{}"
        try:
            arguments = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise RuntimeError(
                f"tool {acc.name or index} arguments are not JSON: {raw}"
            ) from exc
        if not isinstance(arguments, dict):
            raise RuntimeError(
                f"tool {acc.name or index} arguments must be a JSON object"
            )
        calls.append(
            ToolCall(id=acc.id or f"call-{index}", name=acc.name, arguments=arguments)
        )
    return ModelOutcome(
        text="".join(parts),
        tool_calls=calls,
        summary=summary,
        raw_content=raw_content,
        encrypted_content=encrypted_content,
    )


class ModelClient:
    """Sample one provider response and keep transport details outside the graph."""

    def __init__(
        self,
        model: str | None = None,
        api_key: str | None = None,
        base_url: str | None = None,
        *,
        provider: str = "xai",
    ) -> None:
        if provider not in {"xai", "openai"}:
            raise ValueError("provider must be 'xai' or 'openai'")
        self.provider = provider
        # None means "resolve at call time" from the provider's environment.
        self.api_key = api_key
        if provider == "xai":
            self.model = model or os.environ.get("XAI_MODEL") or "grok-4.7"
            self.base_url = (
                base_url or os.environ.get("XAI_BASE_URL") or "https://api.x.ai/v1"
            )
        else:
            self.model = model or os.environ.get("OPENAI_MODEL") or (
                DEFAULT_OAUTH_MODEL if self._uses_openai_oauth() else ""
            )
            self.base_url = base_url or os.environ.get("OPENAI_BASE_URL") or ""

    def complete(self, prompt: Prompt, emit: Emit) -> ModelOutcome:
        if self._uses_openai_oauth():
            if self.base_url:
                raise RuntimeError(
                    "OPENAI_BASE_URL is for API-key requests. Unset it to use "
                    "ChatGPT OAuth with the ChatGPT backend."
                )
            return complete_oauth(prompt, self.model or DEFAULT_OAUTH_MODEL, emit)
        api_key = self._resolve_api_key()
        if not self.model:
            raise RuntimeError(
                "OpenAI requires --model or OPENAI_MODEL to be set."
            )
        options = {"api_key": api_key, "timeout": 180.0}
        if self.base_url:
            options["base_url"] = self.base_url
        client = OpenAI(**options)
        stream = client.chat.completions.create(
            model=self.model,
            messages=prompt.messages,
            tools=prompt.tools,
            stream=True,
        )
        parts: list[str] = []
        reasoning: list[str] = []
        raw: list[str] = []
        encrypted: list[str] = []
        tools: dict[int, _ToolAcc] = {}
        for chunk in stream:
            delta = chunk.choices[0].delta
            reasoning_at = len(reasoning)
            raw_at = len(raw)
            new_text = fold_chat_delta(parts, tools, delta, reasoning, raw, encrypted)
            for thought in reasoning[reasoning_at:]:
                emit(reasoning_content_delta(thought))
            for private in raw[raw_at:]:
                emit(reasoning_raw_content_delta(private))
            if new_text:
                emit(agent_message_content_delta(new_text))
        return finish_outcome(
            parts,
            tools,
            summary="".join(reasoning),
            raw_content="".join(raw),
            encrypted_content="".join(encrypted),
        )

    def _uses_openai_oauth(self) -> bool:
        return (
            self.provider == "openai"
            and not self.api_key
            and not os.environ.get("OPENAI_API_KEY")
            and openai_oauth.has_login()
        )

    def _resolve_api_key(self) -> str:
        if self.provider == "xai":
            return resolve_api_key(self.api_key)
        if self.api_key:
            return self.api_key
        api_key = os.environ.get("OPENAI_API_KEY") or ""
        if not api_key:
            raise RuntimeError(
                "No OpenAI credential. Run `microdex login --provider openai`, "
                "or set OPENAI_API_KEY."
            )
        return api_key
