from __future__ import annotations

import base64
import json
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from app.main import create_app
from app.settings import Settings
from app.store import MemoryStore

ISSUER = "https://example.okta.com/oauth2/aus123"
GATEWAY = "https://bedrock-runtime.us-east-1.amazonaws.com/gateway/gw_test"
PUBLIC = "https://bridge.example.com"


def make_settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = dict(
        gateway_url=GATEWAY,
        okta_issuer=ISSUER,
        okta_client_id="0oaclient",
        okta_client_secret="secret",
        public_base_url=PUBLIC,
        encryption_keys=[Fernet.generate_key().decode()],
        dynamodb_table="cursor-bridge-sessions",
        model_map={"bedrock-claude-haiku": "us.anthropic.claude-haiku-4-5"},
    )
    values.update(overrides)
    return Settings(_env_file=None, **values)


def fake_jwt(claims: dict[str, Any]) -> str:
    enc = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b"=").decode()
    return f"{enc({'alg': 'none'})}.{enc(claims)}.sig"


class FakeUpstream:
    """Okta + Bedrock Gateway, recorded so tests can assert on what was sent."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.issued = 0
        self.access_ttl = 3600
        self.refresh_ok = True
        self.gateway_handler: Callable[[httpx.Request], httpx.Response] | None = None
        self.revoked: list[str] = []

    def _tokens(self, user: str) -> httpx.Response:
        self.issued += 1
        return httpx.Response(200, json={
            "access_token": fake_jwt({"sub": f"{user}@example.com", "uid": f"00u{user}",
                                      "n": self.issued}),
            "expires_in": self.access_ttl,
            "refresh_token": f"rt-{user}-{self.issued}",
            "token_type": "Bearer",
        })

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        url = str(request.url)
        if url == f"{ISSUER}/.well-known/openid-configuration":
            return httpx.Response(200, json={
                "issuer": ISSUER,
                "authorization_endpoint": f"{ISSUER}/v1/authorize",
                "token_endpoint": f"{ISSUER}/v1/token",
                "revocation_endpoint": f"{ISSUER}/v1/revoke",
            })
        if url == f"{ISSUER}/v1/token":
            form = parse_qs(request.content.decode())
            grant = form["grant_type"][0]
            if grant == "authorization_code":
                assert form["code_verifier"][0]
                return self._tokens(form["code"][0])
            if grant == "refresh_token":
                if not self.refresh_ok:
                    return httpx.Response(400, json={"error": "invalid_grant",
                                                     "error_description": "expired"})
                user = form["refresh_token"][0].split("-")[1]
                return self._tokens(user)
        if url == f"{ISSUER}/v1/revoke":
            self.revoked.append(parse_qs(request.content.decode())["token"][0])
            return httpx.Response(200)
        if url.startswith(GATEWAY) and self.gateway_handler:
            return self.gateway_handler(request)
        return httpx.Response(404, json={"error": {"message": f"unexpected {url}"}})

    def gateway_requests(self) -> list[httpx.Request]:
        return [r for r in self.requests if str(r.url).startswith(GATEWAY)]


@pytest.fixture
def upstream() -> FakeUpstream:
    return FakeUpstream()


@pytest.fixture
def make_client(upstream: FakeUpstream):
    clients: list[TestClient] = []

    def _make(**overrides: Any) -> TestClient:
        app = create_app(make_settings(**overrides), store=MemoryStore(),
                         transport=httpx.MockTransport(upstream))
        client = TestClient(app, base_url=PUBLIC)
        client.__enter__()
        clients.append(client)
        return client

    yield _make
    for c in clients:
        c.__exit__(None, None, None)


def sign_in(client: TestClient, user: str = "alice") -> str:
    """Run /login -> Okta -> /callback and return the bridge token from the page."""
    resp = client.get("/login", follow_redirects=False)
    assert resp.status_code == 302
    state = parse_qs(urlparse(resp.headers["location"]).query)["state"][0]
    page = client.get("/callback", params={"code": user, "state": state})
    assert page.status_code == 200, page.text
    start = page.text.index("bgw_")
    return page.text[start:page.text.index("<", start)]
