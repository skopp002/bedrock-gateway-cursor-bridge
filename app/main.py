"""OpenAI-compatible front door for Cursor -> Amazon Bedrock Gateway, per Okta user.

Cursor (bridge token) -> bridge -> Gateway (that user's Okta access token)

* Names the gateway lists for the developer on ``/anthropic/v1/models`` (the
  policy's Claude aliases and profiles): Chat Completions are translated to
  Anthropic Messages and sent to ``/gateway/<id>/anthropic/v1/messages``.
* Every other model: the request is forwarded unchanged to
  ``/gateway/<id>/openai/v1/...``.

The bridge holds no AWS credentials and no model catalog. Bedrock Gateway's
CUSTOM_JWT authorizer verifies each user's Okta token; its policy decides the
names, access, routing and limits. The gateway's limit and retry headers are
passed back to Cursor.
"""

from __future__ import annotations

import json
import logging
import secrets
import time
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator

import httpx
from fastapi import Depends, FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse

from app import __version__
from app.catalog import Catalog, ModelCatalog
from app.okta import OktaClient, OktaError, new_pkce_pair
from app.pages import error_page, landing_page, token_page
from app.sessions import Caller, SessionInvalid, SessionManager, hash_token
from app.settings import Settings, get_settings
from app.store import DynamoDbStore, Store, TokenCipher
from app.translate import (
    StreamTranslator,
    anthropic_message_to_openai_chat,
    build_anthropic_body,
    sse,
)

logger = logging.getLogger("bedrock-gateway-cursor-bridge")

LOGIN_COOKIE = "bgw_login_state"
LOGIN_TTL_S = 600
NO_STORE = {"Cache-Control": "no-store", "Pragma": "no-cache"}
STREAM_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}

# Gateway response headers passed back to Cursor. Cursor's OpenAI client honours
# retry-after / x-should-retry, so a used-up daily cap stops retries instead of
# hammering the gateway; the rest identify the request and its limit headroom.
_RELAY_EXACT = {"x-amzn-requestid", "retry-after", "retry-after-ms", "x-should-retry"}
_RELAY_PREFIXES = ("x-amzn-gateway-", "anthropic-ratelimit-")

# Gateway HTTP status -> OpenAI error type, so Cursor shows the right message.
_ERROR_TYPES = {400: "invalid_request_error", 401: "authentication_error",
                403: "permission_error", 404: "not_found_error", 429: "rate_limit_error"}


def gateway_headers(headers: httpx.Headers) -> dict[str, str]:
    return {k: v for k, v in headers.items()
            if k.lower() in _RELAY_EXACT or k.lower().startswith(_RELAY_PREFIXES)}


def _log_gateway(who: "Caller", model: str, route: str, resp: httpx.Response) -> None:
    h = resp.headers
    logger.info(
        "gateway uid=%s model=%s route=%s status=%s request_id=%s refusal=%s "
        "limit=%s remaining=%s%s used_pct=%s retries=%s",
        who.uid, model, route, resp.status_code, h.get("x-amzn-requestid"),
        h.get("x-amzn-gateway-refusal"), h.get("x-amzn-gateway-limit-name"),
        h.get("x-amzn-gateway-limit-remaining"), h.get("x-amzn-gateway-limit-unit", ""),
        h.get("x-amzn-gateway-limit-used-percent"), h.get("x-amzn-gateway-retries"))


class BridgeError(Exception):
    def __init__(self, status: int, message: str, *, type_: str = "invalid_request_error",
                 code: str | None = None, headers: dict[str, str] | None = None) -> None:
        super().__init__(message)
        self.status, self.message, self.type, self.code = status, message, type_, code
        self.headers = headers or {}


def _error_json(status: int, message: Any, type_: str, code: Any = None,
                headers: dict[str, str] | None = None) -> JSONResponse:
    return JSONResponse(status_code=status, headers=headers,
                        content={"error": {"message": message, "type": type_, "code": code}})


def _bearer(request: Request) -> str | None:
    header = request.headers.get("authorization") or ""
    scheme, _, value = header.partition(" ")
    return value.strip() if scheme.lower() == "bearer" and value else None


def create_app(settings: Settings | None = None, *, store: Store | None = None,
               transport: httpx.AsyncBaseTransport | None = None) -> FastAPI:
    settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        http = httpx.AsyncClient(
            transport=transport,
            timeout=httpx.Timeout(settings.request_timeout_s, connect=10.0),
            limits=httpx.Limits(max_connections=200, max_keepalive_connections=50),
        )
        okta = OktaClient(http, issuer=settings.okta_issuer,
                          client_id=settings.okta_client_id,
                          client_secret=settings.okta_client_secret,
                          scopes=settings.okta_scopes, redirect_uri=settings.redirect_uri)
        session_store = store or DynamoDbStore(settings.dynamodb_table, settings.aws_region)
        app.state.http = http
        app.state.okta = okta
        app.state.sessions = SessionManager(
            session_store, TokenCipher(settings.encryption_keys), okta,
            ttl_days=settings.session_ttl_days, refresh_skew_s=settings.refresh_skew_s)
        app.state.store = session_store
        app.state.catalog = ModelCatalog(http, settings.gateway_url, settings.model_list_ttl_s)
        try:
            yield
        finally:
            await http.aclose()

    app = FastAPI(title="Bedrock Gateway Cursor Bridge", version=__version__,
                  lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    @app.exception_handler(BridgeError)
    async def _bridge_error(_: Request, exc: BridgeError) -> JSONResponse:
        return _error_json(exc.status, exc.message, exc.type, exc.code, exc.headers)

    @app.exception_handler(Exception)
    async def _unhandled(_: Request, exc: Exception) -> JSONResponse:
        logger.exception("unhandled error")
        return _error_json(500, "internal bridge error", "proxy_error")

    async def caller(request: Request) -> Caller:
        try:
            return await request.app.state.sessions.caller_for(_bearer(request))
        except SessionInvalid as exc:
            raise BridgeError(
                401, f"{str(exc).rstrip('.')}. Sign in at {settings.public_base_url}/login "
                "and paste the new bridge token into Cursor.",
                code="invalid_api_key") from exc
        except OktaError as exc:
            logger.warning("okta refresh failed: %s", exc)
            raise BridgeError(502, "Could not refresh your Okta token; try again shortly.",
                              type_="proxy_error") from exc

    # ------------------------------------------------------------------ sign-in
    @app.get("/", response_class=HTMLResponse)
    async def index() -> HTMLResponse:
        return HTMLResponse(landing_page())

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok", "version": __version__}

    @app.get("/login")
    async def login(request: Request) -> Response:
        state, nonce = secrets.token_urlsafe(32), secrets.token_urlsafe(16)
        verifier, challenge = new_pkce_pair()
        await request.app.state.store.put_pending(state, {"verifier": verifier}, LOGIN_TTL_S)
        url = await request.app.state.okta.authorize_url(
            state=state, nonce=nonce, code_challenge=challenge)
        resp = RedirectResponse(url, status_code=302, headers=NO_STORE)
        # Binds the login to this browser so a callback link cannot be replayed elsewhere.
        resp.set_cookie(LOGIN_COOKIE, state, max_age=LOGIN_TTL_S, httponly=True,
                        secure=settings.cookies_secure, samesite="lax", path="/callback")
        return resp

    @app.get("/callback")
    async def callback(request: Request, code: str | None = None, state: str | None = None,
                       error: str | None = None,
                       error_description: str | None = None) -> HTMLResponse:
        def fail(msg: str, status: int = 400) -> HTMLResponse:
            resp = HTMLResponse(error_page(msg), status_code=status, headers=NO_STORE)
            resp.delete_cookie(LOGIN_COOKIE, path="/callback")
            return resp

        if error:
            return fail(f"Okta returned {error}: {error_description or ''}".strip())
        if not code or not state or request.cookies.get(LOGIN_COOKIE) != state:
            return fail("This sign-in link is invalid or was started in another browser.")
        pending = await request.app.state.store.pop_pending(state)
        if not pending:
            return fail("This sign-in attempt expired. Start again.")
        try:
            tokens = await request.app.state.okta.exchange_code(code, pending["verifier"])
            bridge_token, record = await request.app.state.sessions.create(tokens)
        except OktaError as exc:
            return fail(str(exc), status=502)
        catalog = await request.app.state.catalog.fetch(tokens.access_token)
        resp = HTMLResponse(
            token_page(bridge_token=bridge_token, subject=record["subject"],
                       base_url=settings.public_base_url,
                       aliases=sorted(catalog.cursor_names())),
            headers=NO_STORE)
        resp.delete_cookie(LOGIN_COOKIE, path="/callback")
        return resp

    @app.get("/v1/session")
    async def whoami(who: Caller = Depends(caller)) -> dict[str, Any]:
        return {"subject": who.subject, "uid": who.uid}

    @app.post("/v1/session/revoke")
    async def revoke(request: Request) -> Response:
        token = _bearer(request)
        if not token or not await request.app.state.sessions.revoke(token):
            raise BridgeError(404, "No such session", code="invalid_api_key")
        request.app.state.catalog.forget(hash_token(token))
        return Response(status_code=204)

    # ------------------------------------------------------------------ models
    async def catalog_for(request: Request, who: Caller) -> Catalog:
        return await request.app.state.catalog.for_caller(who.session_id, who.access_token)

    @app.get("/v1/models")
    @app.get("/models")
    async def list_models(request: Request, who: Caller = Depends(caller)) -> dict[str, Any]:
        """The developer's catalog as the gateway policy defines it."""
        now = int(time.time())
        names = (await catalog_for(request, who)).cursor_names()
        return {"object": "list", "data": [
            {"id": n, "object": "model", "created": now, "owned_by": "bedrock-gateway"}
            for n in names]}

    # ------------------------------------------------------------------ inference
    async def _open(request: Request, url: str, *, who: Caller, model: str, content: bytes,
                    anthropic: bool) -> httpx.Response:
        headers = {"Authorization": f"Bearer {who.access_token}",
                   "Content-Type": "application/json"}
        if anthropic:
            headers["anthropic-version"] = settings.anthropic_version
        upstream = request.app.state.http.build_request("POST", url, headers=headers,
                                                        content=content)
        try:
            resp = await request.app.state.http.send(upstream, stream=True)
        except httpx.HTTPError as exc:
            raise BridgeError(502, f"Could not reach Bedrock Gateway: {type(exc).__name__}",
                              type_="proxy_error") from exc
        _log_gateway(who, model, "messages" if anthropic else "openai", resp)
        if resp.status_code >= 400:
            raw = await resp.aread()
            await resp.aclose()
            try:
                detail: Any = json.loads(raw)
                detail = detail.get("error", detail) if isinstance(detail, dict) else detail
            except ValueError:
                detail = raw.decode("utf-8", errors="replace")
            message = detail.get("message", detail) if isinstance(detail, dict) else detail
            logger.warning("gateway status=%s uid=%s detail=%s", resp.status_code, who.uid,
                           message)
            # The refusal header names the gateway's own reason (for example
            # gateway_spending_limit_exceeded), which a model throttle never carries.
            code = resp.headers.get("x-amzn-gateway-refusal") or (
                detail.get("type") if isinstance(detail, dict) else None)
            raise BridgeError(resp.status_code, message,
                              type_=_ERROR_TYPES.get(resp.status_code, "gateway_error"),
                              code=code, headers=gateway_headers(resp.headers))
        return resp

    async def _passthrough(request: Request, who: Caller, path: str, model: str, raw: bytes,
                           stream: bool) -> Response:
        resp = await _open(request, f"{settings.openai_base}/{path}", who=who, model=model,
                           content=raw, anthropic=False)
        media = resp.headers.get("content-type", "application/json")
        relayed = gateway_headers(resp.headers)
        if not stream:
            body = await resp.aread()
            await resp.aclose()
            return Response(body, status_code=resp.status_code, media_type=media,
                            headers=relayed)

        async def relay() -> AsyncIterator[bytes]:
            try:
                async for chunk in resp.aiter_raw():
                    yield chunk
            finally:
                await resp.aclose()

        return StreamingResponse(relay(), media_type=media,
                                 headers={**relayed, **STREAM_HEADERS})

    async def _read_json(request: Request) -> tuple[bytes, dict[str, Any]]:
        raw = await request.body()
        try:
            payload = json.loads(raw)
        except ValueError as exc:
            raise BridgeError(400, "Request body must be JSON") from exc
        if not isinstance(payload, dict) or not isinstance(payload.get("model"), str):
            raise BridgeError(400, "Request must include a 'model' string")
        return raw, payload

    @app.post("/v1/chat/completions")
    @app.post("/chat/completions")
    async def chat_completions(request: Request, who: Caller = Depends(caller)) -> Response:
        raw, payload = await _read_json(request)
        requested = payload["model"]
        stream = bool(payload.get("stream"))
        catalog = await catalog_for(request, who)
        route = catalog.route(requested)

        if route == "openai":
            return await _passthrough(request, who, "chat/completions", requested, raw, stream)

        body = build_anthropic_body(
            payload, model=requested, default_max_tokens=settings.default_max_tokens,
            model_max_tokens=catalog.max_tokens(requested), prompt_cache=settings.prompt_cache)
        resp = await _open(request, settings.messages_url, who=who, model=requested,
                           content=json.dumps(body).encode(), anthropic=True)
        relayed = gateway_headers(resp.headers)

        if not stream:
            data = json.loads(await resp.aread())
            await resp.aclose()
            return JSONResponse(anthropic_message_to_openai_chat(data, requested_model=requested),
                                headers=relayed)

        include_usage = bool((payload.get("stream_options") or {}).get("include_usage"))
        translator = StreamTranslator(requested, include_usage=include_usage)

        async def events() -> AsyncIterator[str]:
            try:
                for line in translator.start():
                    yield line
                async for line in resp.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    try:
                        event = json.loads(line[5:].strip())
                    except ValueError:
                        continue
                    for out in translator.feed(event):
                        yield out
                for line in translator.finish():
                    yield line
            except httpx.HTTPError as exc:
                logger.warning("stream interrupted subject=%s: %s", who.subject, exc)
                yield sse({"error": {"message": "upstream stream interrupted",
                                     "type": "proxy_error"}})
                yield sse("[DONE]")
            finally:
                await resp.aclose()

        return StreamingResponse(events(), media_type="text/event-stream",
                                 headers={**relayed, **STREAM_HEADERS})

    @app.post("/v1/responses")
    @app.post("/responses")
    async def responses(request: Request, who: Caller = Depends(caller)) -> Response:
        raw, payload = await _read_json(request)
        if (await catalog_for(request, who)).route(payload["model"]) == "messages":
            raise BridgeError(
                400, "Claude models are served through /v1/chat/completions on this bridge; "
                     "the Responses API is only passed through for non-Claude models.")
        return await _passthrough(request, who, "responses", payload["model"], raw,
                                  bool(payload.get("stream")))

    return app


def run() -> None:
    import uvicorn

    settings = get_settings()
    logging.basicConfig(level=settings.log_level.upper(),
                        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    uvicorn.run("app.main:create_app", factory=True, host=settings.host, port=settings.port,
                log_level=settings.log_level, proxy_headers=True, forwarded_allow_ips="*")


if __name__ == "__main__":
    run()
