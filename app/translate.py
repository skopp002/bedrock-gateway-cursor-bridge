"""OpenAI Chat Completions <-> Anthropic Messages translation."""

from __future__ import annotations

import json
import re
import time
import uuid
from typing import Any

FINISH_REASONS = {
    "end_turn": "stop",
    "stop_sequence": "stop",
    "pause_turn": "stop",
    "max_tokens": "length",
    "model_context_window_exceeded": "length",
    "tool_use": "tool_calls",
    "refusal": "content_filter",
}

_DATA_URL = re.compile(r"^data:(image/(?:png|jpeg|gif|webp));base64,(.+)$", re.DOTALL)


def _text_of(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict) and isinstance(block.get("text"), str):
                parts.append(block["text"])
        return "".join(parts)
    return str(content)


def _user_blocks(content: Any) -> list[dict[str, Any]]:
    """OpenAI user content -> Anthropic blocks, dropping empty text (the API rejects it)."""
    if not isinstance(content, list):
        text = _text_of(content)
        return [{"type": "text", "text": text}] if text.strip() else []
    blocks: list[dict[str, Any]] = []
    for part in content:
        if isinstance(part, str):
            part = {"type": "text", "text": part}
        if not isinstance(part, dict):
            continue
        kind = part.get("type")
        if kind == "text":
            text = str(part.get("text") or "")
            if text.strip():
                blocks.append({"type": "text", "text": text})
        elif kind == "image_url":
            url = (part.get("image_url") or {}).get("url", "")
            match = _DATA_URL.match(url)
            if match:
                blocks.append({
                    "type": "image",
                    "source": {"type": "base64", "media_type": match.group(1),
                               "data": match.group(2)},
                })
            else:
                # Bedrock serves images as base64 only; remote URLs are not fetched.
                blocks.append({"type": "text",
                               "text": "[image omitted: only base64 data URLs are supported]"})
    return blocks


def openai_tools_to_anthropic(tools: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    converted: list[dict[str, Any]] = []
    for tool in tools or []:
        fn = tool.get("function") if tool.get("type") == "function" else None
        if isinstance(fn, dict) and fn.get("name"):
            schema = fn.get("parameters")
            if not isinstance(schema, dict):
                schema = {}
            if schema.get("type") != "object":
                schema = {"properties": {}, **schema, "type": "object"}
            item: dict[str, Any] = {"name": fn["name"], "input_schema": schema}
            if fn.get("description"):
                item["description"] = fn["description"]
            converted.append(item)
    return converted


def openai_tool_choice_to_anthropic(tool_choice: Any, *,
                                    parallel_tool_calls: bool | None) -> dict[str, Any] | None:
    """Map tool_choice. Current Claude models reject forced choice (any/tool) with a
    400, so "required" and named functions become "auto"."""
    if tool_choice == "none":
        return {"type": "none"}
    if parallel_tool_calls is False:
        return {"type": "auto", "disable_parallel_tool_use": True}
    if tool_choice == "required" or isinstance(tool_choice, dict):
        return {"type": "auto"}
    return None


def openai_messages_to_anthropic(
    messages: list[dict[str, Any]],
) -> tuple[str | None, list[dict[str, Any]]]:
    system_parts: list[str] = []
    out: list[dict[str, Any]] = []
    # Index of the user message currently collecting tool_result blocks, if any.
    tool_results_at: int | None = None

    for msg in messages:
        role = msg.get("role")
        content = msg.get("content")

        if role in ("system", "developer"):
            text = _text_of(content)
            if text.strip():
                system_parts.append(text)
            continue

        if role == "tool":
            result: dict[str, Any] = {
                "type": "tool_result",
                "tool_use_id": msg.get("tool_call_id") or "",
            }
            text = _text_of(content)
            if text:
                result["content"] = text
            if tool_results_at is not None:
                out[tool_results_at]["content"].append(result)
            else:
                out.append({"role": "user", "content": [result]})
                tool_results_at = len(out) - 1
            continue

        tool_results_at = None

        if role == "user":
            blocks = _user_blocks(content)
            if blocks:
                out.append({"role": "user", "content": blocks})
            continue

        if role == "assistant":
            blocks = []
            text = _text_of(content)
            if text.strip():
                blocks.append({"type": "text", "text": text})
            for call in msg.get("tool_calls") or []:
                fn = call.get("function") or {}
                raw = fn.get("arguments") or "{}"
                try:
                    args = json.loads(raw) if isinstance(raw, str) else raw
                except json.JSONDecodeError:
                    args = {"_raw": raw}
                blocks.append({
                    "type": "tool_use",
                    "id": call.get("id") or f"toolu_{uuid.uuid4().hex}",
                    "name": fn.get("name") or "unknown",
                    "input": args if isinstance(args, dict) else {"value": args},
                })
            if blocks:
                out.append({"role": "assistant", "content": blocks})

    if not out or out[0]["role"] != "user":
        # Messages must start with a non-empty user turn.
        out.insert(0, {"role": "user", "content": [{"type": "text", "text": "Continue."}]})

    system = "\n\n".join(system_parts) if system_parts else None
    return system, out


def build_anthropic_body(
    request: dict[str, Any],
    *,
    model: str,
    default_max_tokens: int,
    model_max_tokens: int | None = None,
    prompt_cache: str = "off",
) -> dict[str, Any]:
    """temperature/top_p/top_k are not forwarded: current Claude models return 400.

    ``model_max_tokens`` is the output ceiling the gateway lists for the model; the
    request is clamped to it. ``prompt_cache`` ("off", "5m", "1h") adds two cache
    breakpoints: after the system prompt (which also covers the tools) and after the
    latest turn, so each agent step re-reads the conversation from cache.
    """
    system, messages = openai_messages_to_anthropic(request.get("messages") or [])
    max_tokens = (request.get("max_completion_tokens") or request.get("max_tokens")
                  or default_max_tokens)
    max_tokens = int(max_tokens)
    if model_max_tokens:
        max_tokens = min(max_tokens, model_max_tokens)
    body: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "max_tokens": max_tokens,
        "stream": bool(request.get("stream")),
    }
    if system:
        body["system"] = system

    stop = request.get("stop")
    if stop:
        seqs = [stop] if isinstance(stop, str) else list(stop)
        seqs = [s for s in seqs if isinstance(s, str) and s.strip()]
        if seqs:
            body["stop_sequences"] = seqs

    tools = openai_tools_to_anthropic(request.get("tools"))
    if tools:
        body["tools"] = tools
        choice = openai_tool_choice_to_anthropic(
            request.get("tool_choice"),
            parallel_tool_calls=request.get("parallel_tool_calls"),
        )
        if choice is not None:
            body["tool_choice"] = choice

    if prompt_cache != "off":
        _add_cache_breakpoints(body, prompt_cache)
    return body


def _add_cache_breakpoints(body: dict[str, Any], ttl: str) -> None:
    marker: dict[str, Any] = {"type": "ephemeral"}
    if ttl == "1h":
        marker["ttl"] = "1h"
    if body.get("system"):
        body["system"] = [{"type": "text", "text": body["system"],
                           "cache_control": dict(marker)}]
    elif body.get("tools"):
        body["tools"][-1]["cache_control"] = dict(marker)
    last = body["messages"][-1]["content"]
    if last:
        last[-1]["cache_control"] = dict(marker)


def _usage(usage: dict[str, Any]) -> dict[str, Any]:
    cached = int(usage.get("cache_read_input_tokens") or 0)
    prompt = (int(usage.get("input_tokens") or 0) + cached
              + int(usage.get("cache_creation_input_tokens") or 0))
    completion = int(usage.get("output_tokens") or 0)
    return {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": prompt + completion,
        "prompt_tokens_details": {"cached_tokens": cached},
    }


def anthropic_message_to_openai_chat(msg: dict[str, Any], *, requested_model: str) -> dict[str, Any]:
    text_parts: list[str] = []
    tool_calls: list[dict[str, Any]] = []
    for block in msg.get("content") or []:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "text":
            text_parts.append(str(block.get("text") or ""))
        elif block.get("type") == "tool_use":
            tool_calls.append({
                "id": block.get("id") or f"call_{uuid.uuid4().hex}",
                "type": "function",
                "function": {"name": block.get("name") or "unknown",
                             "arguments": json.dumps(block.get("input") or {})},
            })
        # thinking / redacted_thinking blocks have no Chat Completions equivalent.

    message: dict[str, Any] = {"role": "assistant",
                               "content": "".join(text_parts) if text_parts else None}
    if tool_calls:
        message["tool_calls"] = tool_calls
    return {
        "id": f"chatcmpl-{msg.get('id') or uuid.uuid4().hex}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": requested_model,
        "choices": [{
            "index": 0,
            "message": message,
            "finish_reason": FINISH_REASONS.get(msg.get("stop_reason") or "", "stop"),
        }],
        "usage": _usage(msg.get("usage") or {}),
    }


def sse(payload: dict[str, Any] | str) -> str:
    data = payload if isinstance(payload, str) else json.dumps(payload, separators=(",", ":"))
    return f"data: {data}\n\n"


class StreamTranslator:
    """Anthropic Messages SSE events -> OpenAI chat.completion.chunk SSE lines."""

    def __init__(self, requested_model: str, *, include_usage: bool) -> None:
        self.id = f"chatcmpl-{uuid.uuid4().hex}"
        self.created = int(time.time())
        self.model = requested_model
        self.include_usage = include_usage
        self._tool_index = -1
        self._block_is_tool = False
        self._usage: dict[str, Any] = {}
        self._finished = False

    def _chunk(self, delta: dict[str, Any], finish: str | None = None) -> str:
        return sse({
            "id": self.id, "object": "chat.completion.chunk", "created": self.created,
            "model": self.model,
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
        })

    def start(self) -> list[str]:
        return [self._chunk({"role": "assistant", "content": ""})]

    def feed(self, event: dict[str, Any]) -> list[str]:
        kind = event.get("type")
        if kind == "message_start":
            self._usage.update((event.get("message") or {}).get("usage") or {})
            return []
        if kind == "content_block_start":
            block = event.get("content_block") or {}
            self._block_is_tool = block.get("type") == "tool_use"
            if not self._block_is_tool:
                return []
            self._tool_index += 1
            return [self._chunk({"tool_calls": [{
                "index": self._tool_index, "id": block.get("id"), "type": "function",
                "function": {"name": block.get("name") or "", "arguments": ""},
            }]})]
        if kind == "content_block_delta":
            delta = event.get("delta") or {}
            if delta.get("type") == "text_delta" and delta.get("text"):
                return [self._chunk({"content": delta["text"]})]
            if (delta.get("type") == "input_json_delta" and self._block_is_tool
                    and delta.get("partial_json")):
                return [self._chunk({"tool_calls": [{
                    "index": self._tool_index,
                    "function": {"arguments": delta["partial_json"]},
                }]})]
            return []  # thinking_delta, signature_delta, ...
        if kind == "content_block_stop":
            self._block_is_tool = False
            return []
        if kind == "message_delta":
            self._usage.update(event.get("usage") or {})
            reason = (event.get("delta") or {}).get("stop_reason")
            if reason:
                self._finished = True
                return [self._chunk({}, FINISH_REASONS.get(reason, "stop"))]
            return []
        if kind == "error":
            err = event.get("error") or {}
            return [sse({"error": {"message": err.get("message") or "upstream error",
                                   "type": err.get("type") or "gateway_error"}})]
        return []  # ping, message_stop

    def finish(self) -> list[str]:
        out: list[str] = []
        if self.include_usage:
            out.append(sse({
                "id": self.id, "object": "chat.completion.chunk", "created": self.created,
                "model": self.model, "choices": [], "usage": _usage(self._usage),
            }))
        out.append(sse("[DONE]"))
        return out
