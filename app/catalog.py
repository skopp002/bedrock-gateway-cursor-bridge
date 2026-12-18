"""Per-developer model catalog, read from Bedrock Gateway's own listings.

The gateway policy owns the catalog: its aliases (``user_models.model_groups``),
passthrough providers and ``target_filtering`` decide which names each developer
sees. The gateway lists them per caller on two paths:

* ``/anthropic/v1/models``: names served on Messages. The bridge translates these.
* ``/openai/v1/models``: names served on Chat Completions and Responses. The
  bridge passes these through unchanged.

The bridge asks with the developer's own Okta access token, so every developer
gets the catalog the policy gives them. Listings are cached briefly per session,
because they count against the account's Bedrock metadata request quota.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import Literal

import httpx

logger = logging.getLogger("bedrock-gateway-cursor-bridge")

Route = Literal["messages", "openai"]


@dataclass(frozen=True)
class Catalog:
    # name -> the model's max output tokens, when the gateway reports it
    messages: dict[str, int | None] = field(default_factory=dict)
    openai: tuple[str, ...] = ()
    complete: bool = True

    def route(self, model: str) -> Route:
        if model in self.messages:
            return "messages"
        if model in self.openai:
            return "openai"
        # Not listed for this caller. Send it to the API its name implies, and the
        # gateway answers with its own refusal (not served, unroutable, ...).
        return "messages" if "anthropic." in model else "openai"

    def max_tokens(self, model: str) -> int | None:
        return self.messages.get(model)

    def cursor_names(self) -> list[str]:
        """Names to show Cursor. Cursor sends every ``claude-*`` name to its own
        Anthropic key and never to the OpenAI base URL, so those are dropped."""
        names = dict.fromkeys([*self.messages, *self.openai])
        return [n for n in names if not n.startswith("claude-")]


class ModelCatalog:
    def __init__(self, http: httpx.AsyncClient, gateway_url: str, ttl_s: float) -> None:
        self._http = http
        self._gateway = gateway_url
        self._ttl = ttl_s
        self._cache: dict[str, tuple[float, Catalog]] = {}

    async def for_caller(self, session_id: str, access_token: str) -> Catalog:
        hit = self._cache.get(session_id)
        if hit and hit[0] > time.monotonic():
            return hit[1]
        catalog = await self.fetch(access_token)
        if catalog.complete:
            if len(self._cache) > 10_000:
                self._cache.clear()
            self._cache[session_id] = (time.monotonic() + self._ttl, catalog)
        return catalog

    def forget(self, session_id: str) -> None:
        self._cache.pop(session_id, None)

    async def fetch(self, access_token: str) -> Catalog:
        headers = {"Authorization": f"Bearer {access_token}"}
        anthropic, openai = await asyncio.gather(
            self._list(f"{self._gateway}/anthropic/v1/models", headers),
            self._list(f"{self._gateway}/openai/v1/models", headers),
        )
        messages = {
            m["id"]: m.get("max_tokens") if isinstance(m.get("max_tokens"), int) else None
            for m in anthropic or [] if isinstance(m.get("id"), str)
        }
        names = tuple(m["id"] for m in openai or [] if isinstance(m.get("id"), str))
        complete = anthropic is not None and openai is not None
        for name in [*messages, *names]:
            if name.startswith("claude-"):
                logger.warning("gateway serves %r, which Cursor cannot send to the bridge; "
                               "rename the alias so it does not start with 'claude-'", name)
        return Catalog(messages=messages, openai=names, complete=complete)

    async def _list(self, url: str, headers: dict[str, str]) -> list[dict] | None:
        try:
            resp = await self._http.get(url, headers=headers)
        except httpx.HTTPError:
            logger.warning("gateway model list failed url=%s", url, exc_info=True)
            return None
        if resp.status_code != 200:
            logger.warning("gateway model list status=%s url=%s refusal=%s", resp.status_code,
                           url, resp.headers.get("x-amzn-gateway-refusal"))
            return None
        try:
            data = resp.json().get("data", [])
        except ValueError:
            return None
        return [m for m in data if isinstance(m, dict)]
