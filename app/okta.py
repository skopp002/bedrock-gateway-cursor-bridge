"""Minimal Okta OIDC client: authorization code + PKCE, refresh, revoke.

The bridge never validates access tokens itself. Bedrock Gateway's
CUSTOM_JWT authorizer verifies every token against Okta's JWKS, which is what
makes per-user identity trustworthy. The bridge only reads claims to show
"signed in as" and to log who a request belongs to.
"""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode

import httpx


class OktaError(Exception):
    def __init__(self, message: str, *, invalid_grant: bool = False) -> None:
        super().__init__(message)
        self.invalid_grant = invalid_grant


@dataclass
class TokenSet:
    access_token: str
    expires_at: float
    refresh_token: str | None
    claims: dict[str, Any]


def new_pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
    return verifier, challenge.rstrip(b"=").decode()


def unverified_claims(jwt: str) -> dict[str, Any]:
    """Decode a JWT payload without checking the signature (display/logging only)."""
    try:
        payload = jwt.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return json.loads(base64.urlsafe_b64decode(payload))
    except Exception:
        return {}


class OktaClient:
    def __init__(self, http: httpx.AsyncClient, *, issuer: str, client_id: str,
                 client_secret: str, scopes: str, redirect_uri: str) -> None:
        self._http = http
        self.issuer = issuer
        self.client_id = client_id
        self._client_secret = client_secret
        self.scopes = scopes
        self.redirect_uri = redirect_uri
        self._metadata: dict[str, Any] | None = None

    async def metadata(self) -> dict[str, Any]:
        if self._metadata is None:
            resp = await self._http.get(f"{self.issuer}/.well-known/openid-configuration")
            if resp.status_code != 200:
                raise OktaError(f"Okta discovery failed: HTTP {resp.status_code}")
            self._metadata = resp.json()
        return self._metadata

    async def authorize_url(self, *, state: str, nonce: str, code_challenge: str) -> str:
        md = await self.metadata()
        query = urlencode({
            "client_id": self.client_id,
            "response_type": "code",
            "scope": self.scopes,
            "redirect_uri": self.redirect_uri,
            "state": state,
            "nonce": nonce,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
        })
        return f"{md['authorization_endpoint']}?{query}"

    def _auth(self) -> httpx.BasicAuth:
        return httpx.BasicAuth(self.client_id, self._client_secret)  # client_secret_basic

    async def _token_request(self, form: dict[str, str]) -> TokenSet:
        md = await self.metadata()
        resp = await self._http.post(md["token_endpoint"], data=form, auth=self._auth(),
                                     headers={"Accept": "application/json"})
        try:
            body = resp.json()
        except ValueError:
            body = {}
        if resp.status_code != 200:
            err = body.get("error", f"HTTP {resp.status_code}")
            desc = body.get("error_description", "")
            raise OktaError(f"Okta token request failed: {err} {desc}".strip(),
                            invalid_grant=err == "invalid_grant")
        access = body["access_token"]
        return TokenSet(
            access_token=access,
            expires_at=time.time() + int(body.get("expires_in", 3600)),
            refresh_token=body.get("refresh_token"),
            claims=unverified_claims(access),
        )

    async def exchange_code(self, code: str, code_verifier: str) -> TokenSet:
        return await self._token_request({
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": self.redirect_uri,
            "code_verifier": code_verifier,
        })

    async def refresh(self, refresh_token: str) -> TokenSet:
        return await self._token_request({
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "scope": self.scopes,
        })

    async def revoke(self, refresh_token: str) -> None:
        md = await self.metadata()
        endpoint = md.get("revocation_endpoint")
        if not endpoint:
            return
        await self._http.post(endpoint, auth=self._auth(), data={
            "token": refresh_token, "token_type_hint": "refresh_token"})  # best effort
