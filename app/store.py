"""Session storage.

A *session* links one opaque bridge token (what the developer pastes into
Cursor) to that developer's Okta refresh token. Only the SHA-256 hash of the
bridge token is stored, so a leaked table does not reveal usable bridge tokens.
Okta tokens inside the record are encrypted with Fernet before they reach any
backend.

*Pending* entries hold PKCE state between ``/login`` and ``/callback``; they
live in the same backend so login works behind a load balancer.
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any, Protocol

from cryptography.fernet import Fernet, InvalidToken, MultiFernet


class TokenCipher:
    def __init__(self, keys: list[str]) -> None:
        self._fernet = MultiFernet([Fernet(k.encode()) for k in keys])

    def encrypt(self, value: str) -> str:
        return self._fernet.encrypt(value.encode()).decode()

    def decrypt(self, value: str) -> str:
        try:
            return self._fernet.decrypt(value.encode()).decode()
        except InvalidToken as exc:  # wrong/rotated-out key or tampering
            raise ValueError("stored token could not be decrypted") from exc


class Store(Protocol):
    async def get_session(self, session_id: str) -> dict[str, Any] | None: ...
    async def put_session(self, session_id: str, data: dict[str, Any], expires_at: float) -> None: ...
    async def delete_session(self, session_id: str) -> None: ...
    async def put_pending(self, state: str, data: dict[str, Any], ttl_s: int) -> None: ...
    async def pop_pending(self, state: str) -> dict[str, Any] | None: ...


class MemoryStore:
    """In-process store used by the test suite."""

    def __init__(self) -> None:
        self._sessions: dict[str, tuple[dict[str, Any], float]] = {}
        self._pending: dict[str, tuple[dict[str, Any], float]] = {}

    async def get_session(self, session_id: str) -> dict[str, Any] | None:
        item = self._sessions.get(session_id)
        if not item or item[1] < time.time():
            self._sessions.pop(session_id, None)
            return None
        return dict(item[0])

    async def put_session(self, session_id: str, data: dict[str, Any], expires_at: float) -> None:
        self._sessions[session_id] = (dict(data), expires_at)

    async def delete_session(self, session_id: str) -> None:
        self._sessions.pop(session_id, None)

    async def put_pending(self, state: str, data: dict[str, Any], ttl_s: int) -> None:
        self._pending[state] = (dict(data), time.time() + ttl_s)

    async def pop_pending(self, state: str) -> dict[str, Any] | None:
        item = self._pending.pop(state, None)
        if not item or item[1] < time.time():
            return None
        return item[0]


class DynamoDbStore:
    """Session store for the bridge.

    Table: partition key ``pk`` (String). Enable TTL on attribute ``ttl``
    and server-side encryption with a customer managed KMS key.
    """

    def __init__(self, table_name: str, region: str | None) -> None:
        import boto3  # imported lazily so the other backends don't need it

        self._table = boto3.resource("dynamodb", region_name=region).Table(table_name)

    async def _get(self, pk: str, delete: bool) -> dict[str, Any] | None:
        if delete:
            resp = await asyncio.to_thread(
                self._table.delete_item, Key={"pk": pk}, ReturnValues="ALL_OLD"
            )
            item = resp.get("Attributes")
        else:
            resp = await asyncio.to_thread(
                self._table.get_item, Key={"pk": pk}, ConsistentRead=True
            )
            item = resp.get("Item")
        # DynamoDB TTL deletion is lazy, so expiry is checked here as well.
        if not item or float(item["ttl"]) < time.time():
            return None
        return json.loads(item["data"])

    async def _put(self, pk: str, data: dict[str, Any], exp: float) -> None:
        await asyncio.to_thread(
            self._table.put_item,
            Item={"pk": pk, "data": json.dumps(data), "ttl": int(exp)},
        )

    async def get_session(self, session_id: str) -> dict[str, Any] | None:
        return await self._get(f"session#{session_id}", delete=False)

    async def put_session(self, session_id: str, data: dict[str, Any], expires_at: float) -> None:
        await self._put(f"session#{session_id}", data, expires_at)

    async def delete_session(self, session_id: str) -> None:
        await asyncio.to_thread(self._table.delete_item, Key={"pk": f"session#{session_id}"})

    async def put_pending(self, state: str, data: dict[str, Any], ttl_s: int) -> None:
        await self._put(f"pending#{state}", data, time.time() + ttl_s)

    async def pop_pending(self, state: str) -> dict[str, Any] | None:
        return await self._get(f"pending#{state}", delete=True)
