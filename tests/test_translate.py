import json

from app.translate import (
    StreamTranslator,
    anthropic_message_to_openai_chat,
    build_anthropic_body,
    openai_messages_to_anthropic,
)


def body(request, **kw):
    opts = dict(model="m", default_max_tokens=16000)
    opts.update(kw)
    return build_anthropic_body(request, **opts)


def test_system_and_developer_messages_become_system():
    system, messages = openai_messages_to_anthropic([
        {"role": "system", "content": "Be brief."},
        {"role": "developer", "content": [{"type": "text", "text": "Use Python."}]},
        {"role": "user", "content": "Hi"},
    ])
    assert system == "Be brief.\n\nUse Python."
    assert messages == [{"role": "user", "content": [{"type": "text", "text": "Hi"}]}]


def test_no_empty_content_is_ever_sent():
    _, messages = openai_messages_to_anthropic([
        {"role": "assistant", "content": "earlier reply"},
        {"role": "user", "content": ""},
        {"role": "assistant", "content": None},
        {"role": "user", "content": [{"type": "text", "text": "  "}, {"type": "text", "text": "go"}]},
    ])
    assert messages[0] == {"role": "user", "content": [{"type": "text", "text": "Continue."}]}
    for m in messages:
        assert m["content"], m
        for block in m["content"]:
            if block["type"] == "text":
                assert block["text"].strip()


def test_tool_roundtrip_groups_parallel_results():
    b = body({
        "messages": [
            {"role": "user", "content": "Look up two things"},
            {"role": "assistant", "content": None, "tool_calls": [
                {"id": "c1", "type": "function", "function": {"name": "lookup", "arguments": '{"q":"a"}'}},
                {"id": "c2", "type": "function", "function": {"name": "lookup", "arguments": '{"q":"b"}'}},
            ]},
            {"role": "tool", "tool_call_id": "c1", "content": "A"},
            {"role": "tool", "tool_call_id": "c2", "content": ""},
            {"role": "user", "content": "thanks"},
        ],
        "tools": [{"type": "function", "function": {"name": "lookup", "parameters": {
            "type": "object", "properties": {"q": {"type": "string"}}}}}],
        "tool_choice": "auto",
    })
    assistant, results, follow_up = body_msgs = b["messages"][1:]
    assert [blk["type"] for blk in assistant["content"]] == ["tool_use", "tool_use"]
    assert assistant["content"][0]["input"] == {"q": "a"}
    # Both results in ONE user message (keeps parallel tool use working)
    assert results["role"] == "user"
    assert results["content"] == [
        {"type": "tool_result", "tool_use_id": "c1", "content": "A"},
        {"type": "tool_result", "tool_use_id": "c2"},
    ]
    assert follow_up["content"] == [{"type": "text", "text": "thanks"}]
    assert b["tools"] == [{"name": "lookup", "input_schema": {
        "type": "object", "properties": {"q": {"type": "string"}}}}]
    assert "tool_choice" not in b


def test_sampling_params_are_never_sent():
    req = {"messages": [{"role": "user", "content": "x"}], "temperature": 0.2, "top_p": 0.9}
    b = body(req)
    assert "temperature" not in b and "top_p" not in b


def test_forced_tool_choice_becomes_auto():
    tools = [{"type": "function", "function": {"name": "f"}}]
    req = {"messages": [{"role": "user", "content": "x"}], "tools": tools,
           "tool_choice": {"type": "function", "function": {"name": "f"}},
           "parallel_tool_calls": False}
    assert body(req)["tool_choice"] == {"type": "auto", "disable_parallel_tool_use": True}
    req["parallel_tool_calls"] = None
    assert body(req)["tool_choice"] == {"type": "auto"}
    req["tool_choice"] = "required"
    assert body(req)["tool_choice"] == {"type": "auto"}
    req["tool_choice"] = "none"
    assert body(req)["tool_choice"] == {"type": "none"}
    # schema-less tool gets a valid object schema
    assert body(req)["tools"][0]["input_schema"] == {"properties": {}, "type": "object"}


def test_max_completion_tokens_and_images():
    b = body({"max_completion_tokens": 32000, "messages": [{"role": "user", "content": [
        {"type": "text", "text": "what is this"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
        {"type": "image_url", "image_url": {"url": "https://example.com/x.png"}},
    ]}]})
    assert b["max_tokens"] == 32000
    blocks = b["messages"][0]["content"]
    assert blocks[1] == {"type": "image", "source": {
        "type": "base64", "media_type": "image/png", "data": "AAAA"}}
    assert blocks[2]["type"] == "text" and "omitted" in blocks[2]["text"]


def test_response_translation_with_tools_refusal_and_cache_usage():
    out = anthropic_message_to_openai_chat({
        "id": "msg_1",
        "content": [
            {"type": "thinking", "thinking": ""},
            {"type": "text", "text": "Working"},
            {"type": "tool_use", "id": "toolu_1", "name": "lookup", "input": {"q": "x"}},
        ],
        "stop_reason": "tool_use",
        "usage": {"input_tokens": 10, "cache_read_input_tokens": 90, "output_tokens": 5},
    }, requested_model="bedrock-haiku")
    choice = out["choices"][0]
    assert choice["finish_reason"] == "tool_calls"
    assert choice["message"]["content"] == "Working"
    assert json.loads(choice["message"]["tool_calls"][0]["function"]["arguments"]) == {"q": "x"}
    assert out["usage"] == {"prompt_tokens": 100, "completion_tokens": 5, "total_tokens": 105,
                            "prompt_tokens_details": {"cached_tokens": 90}}
    refusal = anthropic_message_to_openai_chat(
        {"content": [], "stop_reason": "refusal"}, requested_model="m")
    assert refusal["choices"][0]["finish_reason"] == "content_filter"


def _payloads(lines):
    return [json.loads(l[6:]) for l in lines if l.startswith("data: {")]


def test_stream_translator():
    tr = StreamTranslator("alias", include_usage=True)
    events = [
        {"type": "message_start", "message": {"usage": {"input_tokens": 7, "output_tokens": 1}}},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking"}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "hmm"}},
        {"type": "content_block_stop", "index": 0},
        {"type": "content_block_start", "index": 1, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": "Hi"}},
        {"type": "content_block_stop", "index": 1},
        {"type": "content_block_start", "index": 2, "content_block": {"type": "tool_use", "id": "t1", "name": "f"}},
        {"type": "content_block_delta", "index": 2, "delta": {"type": "input_json_delta", "partial_json": '{"a":'}},
        {"type": "content_block_delta", "index": 2, "delta": {"type": "input_json_delta", "partial_json": "1}"}},
        {"type": "content_block_stop", "index": 2},
        {"type": "message_delta", "delta": {"stop_reason": "tool_use"}, "usage": {"output_tokens": 12}},
        {"type": "message_stop"},
    ]
    lines = tr.start()
    for e in events:
        lines += tr.feed(e)
    lines += tr.finish()
    assert lines[-1] == "data: [DONE]\n\n"
    chunks = _payloads(lines)
    deltas = [c["choices"][0]["delta"] for c in chunks if c["choices"]]
    assert deltas[0] == {"role": "assistant", "content": ""}
    assert {"content": "Hi"} in deltas
    assert "hmm" not in json.dumps(chunks)
    tool_args = "".join(d["tool_calls"][0]["function"]["arguments"]
                        for d in deltas if "tool_calls" in d)
    assert json.loads(tool_args) == {"a": 1}
    finishes = [c["choices"][0]["finish_reason"] for c in chunks if c["choices"]]
    assert finishes[-1] == "tool_calls"
    assert chunks[-1]["choices"] == [] and chunks[-1]["usage"]["completion_tokens"] == 12
    assert chunks[-1]["usage"]["prompt_tokens"] == 7


def test_prompt_cache_breakpoints():
    req = {"messages": [{"role": "system", "content": "be brief"},
                        {"role": "user", "content": "hi"}],
           "tools": [{"type": "function", "function": {"name": "f", "parameters": {}}}]}
    body = build_anthropic_body(req, model="m", default_max_tokens=10, prompt_cache="1h")
    marker = {"type": "ephemeral", "ttl": "1h"}
    assert body["system"] == [{"type": "text", "text": "be brief", "cache_control": marker}]
    assert "cache_control" not in body["tools"][-1]  # the system breakpoint covers tools
    assert body["messages"][-1]["content"][-1]["cache_control"] == marker

    no_system = build_anthropic_body({**req, "messages": req["messages"][1:]}, model="m",
                                     default_max_tokens=10, prompt_cache="5m")
    assert no_system["tools"][-1]["cache_control"] == {"type": "ephemeral"}

    off = build_anthropic_body(req, model="m", default_max_tokens=10)
    assert "cache_control" not in json.dumps(off)


def test_max_tokens_clamped_to_model_ceiling():
    req = {"messages": [{"role": "user", "content": "hi"}], "max_tokens": 999999}
    assert build_anthropic_body(req, model="m", default_max_tokens=10,
                                model_max_tokens=64000)["max_tokens"] == 64000
