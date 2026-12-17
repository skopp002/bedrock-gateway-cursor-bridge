"""Bridge sessions: bridge token -> fresh Okta access token for that user."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import secrets
import time
from dataclasses import dataclass
from typing import Any

from app.okta import OktaClient, OktaError, TokenSet
from app.store import Store, TokenCipher

logger = logging.getLogger("bedrock-gateway-cursor-bridge.sessions")

TOKEN_PREFIX = "bgw_"


class SessionInvalid(Exception):
    """The bridge token is unknown/expired, or Okta no longer honours the session."""


@dataclass
class Caller:
    session_id: str
    subject: str  # Okta `sub` (usually the login/email)
    uid: str | None  # Okta `uid` (stable user ID; what the gateway labels caller_id)
    access_token: str


def hash_token(bridge_token: str) -> str:
    return hashlib.sha256(bridge_token.encode()).hexdigest()


class SessionManager:
    def __init__(self, store: Store, cipher: TokenCipher, okta: OktaClient, *,
                 ttl_days: int, refresh_skew_s: int) -> None:
        self._store = store
        self._cipher = cipher
        self._okta = okta
        self._ttl_s = ttl_days * 86400
        self._skew = refresh_skew_s
        self._locks: dict[str, asyncio.Lock] = {}
        # session_id -> (access_token, expires_at, subject, uid). Process-local,
        # so most requests don't touch the store or decrypt anything.
        self._cache: dict[str, tuple[str, float, str, str | None]] = {}

    async def create(self, tokens: TokenSet) -> tuple[str, dict[str, Any]]:
        if not tokens.refresh_token:
            raise OktaError(
                "Okta did not return a refresh token. Enable the Refresh Token grant on "
                "the Okta app and allow the offline_access scope in the authorization "
                "server's access policy."
            )
        bridge_token = TOKEN_PREFIX + secrets.token_urlsafe(32)
        sid = hash_token(bridge_token)
        now = time.time()
        record = {
            "subject": tokens.claims.get("sub") or "unknown",
            "uid": tokens.claims.get("uid"),
            "refresh_token": self._cipher.encrypt(tokens.refresh_token),
            "access_token": self._cipher.encrypt(tokens.access_token),
            "access_expires_at": tokens.expires_at,
            "created_at": now,
            "expires_at": now + self._ttl_s,
        }
        await self._store.put_session(sid, record, record["expires_at"])
        logger.info("session created subject=%s uid=%s", record["subject"], record["uid"])
        return bridge_token, record

    def _fresh(self, expires_at: float) -> bool:
        return expires_at - self._skew > time.time()

    async def caller_for(self, bridge_token: str | None) -> Caller:
        if not bridge_token or not bridge_token.startswith(TOKEN_PREFIX):
            raise SessionInvalid("Missing or malformed bridge token")
        sid = hash_token(bridge_token)

        cached = self._cache.get(sid)
        if cached and self._fresh(cached[1]):
            return Caller(sid, cached[2], cached[3], cached[0])

        lock = self._locks.setdefault(sid, asyncio.Lock())
        async with lock:
            record = await self._store.get_session(sid)
            if record is None:
                self._cache.pop(sid, None)
                raise SessionInvalid("Unknown or expired bridge token")

            # Another worker/instance may have refreshed already.
            if self._fresh(record["access_expires_at"]):
                access = self._cipher.decrypt(record["access_token"])
            else:
                access = await self._refresh(sid, record)

            self._cache[sid] = (access, record["access_expires_at"],
                                record["subject"], record.get("uid"))
            return Caller(sid, record["subject"], record.get("uid"), access)

    async def _refresh(self, sid: str, record: dict[str, Any]) -> str:
        try:
            tokens = await self._okta.refresh(self._cipher.decrypt(record["refresh_token"]))
        except OktaError as exc:
            if exc.invalid_grant:
                # User deactivated, refresh token expired/revoked, or policy changed.
                await self._store.delete_session(sid)
                self._cache.pop(sid, None)
                logger.info("session ended by Okta subject=%s", record["subject"])
                raise SessionInvalid("Your Okta session has ended") from exc
            raise
        record["access_token"] = self._cipher.encrypt(tokens.access_token)
        record["access_expires_at"] = tokens.expires_at
        if tokens.refresh_token:  # Okta refresh token rotation
            record["refresh_token"] = self._cipher.encrypt(tokens.refresh_token)
        await self._store.put_session(sid, record, record["expires_at"])
        return tokens.access_token

    async def revoke(self, bridge_token: str) -> bool:
        sid = hash_token(bridge_token)
        record = await self._store.get_session(sid)
        self._cache.pop(sid, None)
        if record is None:
            return False
        await self._store.delete_session(sid)
        try:
            await self._okta.revoke(self._cipher.decrypt(record["refresh_token"]))
        except Exception:  # local session is gone either way
            logger.warning("Okta revoke failed for subject=%s", record["subject"])
        return True
