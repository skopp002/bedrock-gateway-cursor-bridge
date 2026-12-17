"""End-to-end: Cursor-shaped requests through the bridge to fake Okta + gateway."""

import json
from urllib.parse import parse_qs, urlparse

import httpx

from app.okta import unverified_claims
from tests.conftest import GATEWAY, ISSUER, sign_in

ANTHROPIC_SSE = "".join(
    f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in [
        {"type": "message_start", "message": {"usage": {"input_tokens": 3}}},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "pong"}},
        {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 1}},
        {"type": "message_stop"},
    ])


def gateway_ok(request: httpx.Request) -> httpx.Response:
    path = request.url.path
    if path.endswith("/anthropic/v1/messages"):
        sent = json.loads(request.content)
        if sent.get("stream"):
            return httpx.Response(200, text=ANTHROPIC_SSE,
                                  headers={"content-type": "text/event-stream"})
        return httpx.Response(200, json={"id": "msg_1", "stop_reason": "end_turn",
                                         "content": [{"type": "text", "text": "pong"}],
                                         "usage": {"input_tokens": 3, "output_tokens": 1}})
    if path.endswith("/openai/v1/chat/completions"):
        return httpx.Response(200, json={"id": "x", "object": "chat.completion",
                                         "passthrough": True})
    if path.endswith("/openai/v1/models"):
        return httpx.Response(200, json={"data": [{"id": "openai.gpt-oss-120b"},
                                                  {"id": "us.anthropic.claude-haiku-4-5"},
                                                  {"id": "claude-eng-default"}]})
    return httpx.Response(404)


def auth(token):
    return {"Authorization": f"Bearer {token}"}


def chat(model="bedrock-claude-haiku", **extra):
    return {"model": model, "messages": [{"role": "user", "content": "ping"}], **extra}


def test_login_redirects_to_okta_with_pkce(make_client):
    client = make_client()
    resp = client.get("/login", follow_redirects=False)
    loc = urlparse(resp.headers["location"])
    q = parse_qs(loc.query)
    assert f"{loc.scheme}://{loc.netloc}{loc.path}" == f"{ISSUER}/v1/authorize"
    assert q["code_challenge_method"] == ["S256"]
    assert q["scope"] == ["openid offline_access bedrock.invoke"]
    assert q["redirect_uri"] == ["https://bridge.example.com/callback"]
    cookie = resp.headers["set-cookie"]
    assert "HttpOnly" in cookie and "Secure" in cookie


def test_callback_rejects_state_from_another_browser(make_client):
    client = make_client()
    resp = client.get("/login", follow_redirects=False)
    state = parse_qs(urlparse(resp.headers["location"]).query)["state"][0]
    client.cookies.clear()
    page = client.get("/callback", params={"code": "alice", "state": state})
    assert page.status_code == 400 and "another browser" in page.text


def test_each_user_reaches_gateway_with_their_own_okta_token(make_client, upstream):
    upstream.gateway_handler = gateway_ok
    client = make_client()
    alice, bob = sign_in(client, "alice"), sign_in(client, "bob")
    assert alice != bob

    for token in (alice, bob):
        r = client.post("/v1/chat/completions", headers=auth(token), json=chat())
        assert r.status_code == 200, r.text
        assert r.json()["choices"][0]["message"]["content"] == "pong"

    sent = [r for r in upstream.gateway_requests() if r.url.path.endswith("/messages")]
    subjects = [unverified_claims(r.headers["authorization"].split()[1])["sub"] for r in sent]
    assert subjects == ["alice@example.com", "bob@example.com"]
    assert sent[0].headers["anthropic-version"] == "2023-06-01"
    assert json.loads(sent[0].content)["model"] == "us.anthropic.claude-haiku-4-5"
    # the bridge token itself never leaves the bridge
    for r in upstream.requests:
        assert alice not in str(r.headers.raw) and alice.encode() not in r.content


def test_unknown_or_missing_token_is_401_with_login_hint(make_client, upstream):
    upstream.gateway_handler = gateway_ok
    client = make_client()
    for headers in ({}, auth("bgw_nope"), auth("sk-something-else")):
        r = client.post("/v1/chat/completions", headers=headers, json=chat())
        assert r.status_code == 401
        assert "/login" in r.json()["error"]["message"]
    assert upstream.gateway_requests() == []


def test_access_token_refreshes_and_rotation_is_stored(make_client, upstream):
    upstream.gateway_handler = gateway_ok
    upstream.access_ttl = 30  # below the 60 s refresh skew -> refresh every time
    client = make_client()
    token = sign_in(client)
    issued_at_login = upstream.issued
    client.post("/v1/chat/completions", headers=auth(token), json=chat())
    client.post("/v1/chat/completions", headers=auth(token), json=chat())
    assert upstream.issued == issued_at_login + 2
    refresh_forms = [parse_qs(r.content.decode()) for r in upstream.requests
                     if str(r.url) == f"{ISSUER}/v1/token"
                     and b"refresh_token" in r.content]
    # second refresh used the rotated refresh token from the first one
    assert refresh_forms[1]["refresh_token"] == [f"rt-alice-{issued_at_login + 1}"]


def test_cached_access_token_skips_okta(make_client, upstream):
    upstream.gateway_handler = gateway_ok
    client = make_client()
    token = sign_in(client)
    issued = upstream.issued
    for _ in range(3):
        client.post("/v1/chat/completions", headers=auth(token), json=chat())
    assert upstream.issued == issued


def test_okta_ending_session_forces_relogin(make_client, upstream):
    upstream.gateway_handler = gateway_ok
    upstream.access_ttl = 30
    client = make_client()
    token = sign_in(client)
    upstream.refresh_ok = False  # e.g. user deactivated in Okta
    r = client.post("/v1/chat/completions", headers=auth(token), json=chat())
    assert r.status_code == 401 and "Okta session has ended" in r.json()["error"]["message"]
    upstream.refresh_ok = True
    r = client.post("/v1/chat/completions", headers=auth(token), json=chat())
    assert r.status_code == 401  # session was deleted, not resurrected


def test_streaming_claude(make_client, upstream):
    upstream.gateway_handler = gateway_ok
    client = make_client()
    token = sign_in(client)
    with client.stream("POST", "/v1/chat/completions", headers=auth(token),
                       json=chat(stream=True, stream_options={"include_usage": True})) as r:
        assert r.status_code == 200
        body = "".join(r.iter_text())
    assert '"content":"pong"' in body
    assert '"finish_reason":"stop"' in body
    assert '"completion_tokens":1' in body
    assert body.rstrip().endswith("data: [DONE]")


def test_gateway_error_before_stream_returns_real_status(make_client, upstream):
    upstream.gateway_handler = lambda req: httpx.Response(
        429, json={"error": {"type": "rate_limit_error", "message": "Spend limit reached"}})
    client = make_client()
    token = sign_in(client)
    r = client.post("/v1/chat/completions", headers=auth(token), json=chat(stream=True))
    assert r.status_code == 429
    assert r.json()["error"] == {"message": "Spend limit reached", "type": "gateway_error",
                                 "code": "rate_limit_error"}


def test_non_claude_models_pass_through_unchanged(make_client, upstream):
    upstream.gateway_handler = gateway_ok
    client = make_client()
    token = sign_in(client)
    payload = chat("openai.gpt-oss-120b", temperature=0.3, reasoning_effort="low")
    r = client.post("/v1/chat/completions", headers=auth(token), json=payload)
    assert r.json()["passthrough"] is True
    sent = upstream.gateway_requests()[-1]
    assert str(sent.url) == f"{GATEWAY}/openai/v1/chat/completions"
    assert json.loads(sent.content) == payload
    assert unverified_claims(sent.headers["authorization"].split()[1])["sub"] == "alice@example.com"


def test_models_lists_aliases_and_gateway_models_without_claude_prefix(make_client, upstream):
    upstream.gateway_handler = gateway_ok
    client = make_client()
    token = sign_in(client)
    ids = [m["id"] for m in client.get("/v1/models", headers=auth(token)).json()["data"]]
    assert ids == ["bedrock-claude-haiku", "openai.gpt-oss-120b", "us.anthropic.claude-haiku-4-5"]


def test_revoke_ends_session_and_revokes_at_okta(make_client, upstream):
    upstream.gateway_handler = gateway_ok
    client = make_client()
    token = sign_in(client)
    assert client.get("/v1/session", headers=auth(token)).json()["subject"] == "alice@example.com"
    assert client.post("/v1/session/revoke", headers=auth(token)).status_code == 204
    assert upstream.revoked and upstream.revoked[0].startswith("rt-alice-")
    assert client.get("/v1/session", headers=auth(token)).status_code == 401


def test_responses_api_rejects_claude_but_passes_others(make_client, upstream):
    upstream.gateway_handler = lambda req: httpx.Response(200, json={"ok": True})
    client = make_client()
    token = sign_in(client)
    assert client.post("/v1/responses", headers=auth(token),
                       json={"model": "bedrock-claude-haiku", "input": "x"}).status_code == 400
    r = client.post("/v1/responses", headers=auth(token),
                    json={"model": "openai.gpt-5.4", "input": "x"})
    assert r.json() == {"ok": True}
    assert str(upstream.gateway_requests()[-1].url) == f"{GATEWAY}/openai/v1/responses"
