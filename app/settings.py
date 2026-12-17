from __future__ import annotations

import re
from functools import lru_cache
from typing import Annotated, Literal

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

_GATEWAY_RE = re.compile(
    r"^(https://bedrock-runtime\.[a-z0-9-]+\.amazonaws\.com(?:\.cn)?/gateway/[A-Za-z0-9_-]+)"
    r"(?:/(?:anthropic|openai)(?:/v1(?:/.*)?)?)?$"
)


def _parse_model_map(raw: str) -> dict[str, str]:
    """Parse ``alias:target,alias2:target2``.

    Split on the first ``:`` only, so dated Bedrock IDs such as
    ``us.anthropic.claude-sonnet-4-5-20250929-v1:0`` survive intact.
    """
    mapping: dict[str, str] = {}
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        if ":" not in part:
            raise ValueError(
                f"Invalid MODEL_MAP entry {part!r}; expected alias:gateway-model"
            )
        alias, target = (p.strip() for p in part.split(":", 1))
        if not alias or not target:
            raise ValueError(f"Invalid MODEL_MAP entry {part!r}")
        if alias.startswith("claude-"):
            raise ValueError(
                f"MODEL_MAP alias {alias!r} starts with 'claude-'. Cursor sends every "
                "model beginning with 'claude-' to its Anthropic key, never to the "
                "OpenAI base URL, so this alias would bypass the bridge."
            )
        mapping[alias] = target
    if not mapping:
        raise ValueError("MODEL_MAP must define at least one alias:gateway-model pair")
    return mapping


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # --- Bedrock Gateway -------------------------------------------------
    gateway_url: str = Field(
        ...,
        description="https://bedrock-runtime.<region>.amazonaws.com/gateway/<gatewayId>",
    )

    # --- Okta (OIDC) -----------------------------------------------------
    okta_issuer: str = Field(
        ..., description="Okta custom authorization server, https://<org>/oauth2/<id>"
    )
    okta_client_id: str = Field(..., min_length=1)
    okta_client_secret: str = Field(..., min_length=1)
    okta_scopes: str = "openid offline_access bedrock.invoke"

    # --- Bridge ----------------------------------------------------------
    public_base_url: str = Field(
        ..., description="Public HTTPS origin of this bridge, used for the Okta redirect"
    )
    encryption_keys: Annotated[list[str], NoDecode] = Field(
        ...,
        description="Comma-separated Fernet keys. First encrypts; all decrypt (rotation).",
    )
    dynamodb_table: str = Field(..., min_length=1)
    aws_region: str | None = None
    session_ttl_days: int = Field(default=90, ge=1)
    refresh_skew_s: int = Field(default=60, ge=0)

    # Cursor-facing alias -> gateway model (inference profile ID or policy alias).
    # Every entry is served on the Anthropic Messages path. Any model name not in
    # the map that contains "anthropic." is also sent to Messages; everything else
    # is passed through unchanged to the gateway's OpenAI path.
    model_map: Annotated[dict[str, str], NoDecode] = Field(
        default_factory=lambda: {"bedrock-claude-haiku": "us.anthropic.claude-haiku-4-5"}
    )

    anthropic_version: str = "2023-06-01"
    default_max_tokens: int = Field(default=16000, ge=1)
    request_timeout_s: float = 600.0

    host: str = "127.0.0.1"
    port: int = 4000
    log_level: str = "info"

    # --- validators ------------------------------------------------------
    @field_validator("gateway_url")
    @classmethod
    def _normalize_gateway(cls, value: str) -> str:
        url = value.strip().rstrip("/")
        match = _GATEWAY_RE.match(url)
        if not match:
            raise ValueError(
                "GATEWAY_URL must look like "
                "https://bedrock-runtime.<region>.amazonaws.com/gateway/<gatewayId>"
            )
        return match.group(1)

    @field_validator("okta_issuer")
    @classmethod
    def _check_issuer(cls, value: str) -> str:
        url = value.strip().rstrip("/")
        if not url.startswith("https://"):
            raise ValueError("OKTA_ISSUER must be an https URL")
        if "/oauth2/" not in url:
            raise ValueError(
                "OKTA_ISSUER must be an Okta *custom* authorization server "
                "(https://<org>.okta.com/oauth2/<authServerId>, e.g. /oauth2/default). "
                "Tokens from the org authorization server are not meant to be validated "
                "by third parties such as Bedrock Gateway."
            )
        return url

    @field_validator("public_base_url")
    @classmethod
    def _check_public_url(cls, value: str) -> str:
        url = value.strip().rstrip("/")
        if not (url.startswith("https://") or url.startswith("http://localhost")
                or url.startswith("http://127.0.0.1")):
            raise ValueError("PUBLIC_BASE_URL must be https (http only for localhost)")
        return url

    @field_validator("encryption_keys", mode="before")
    @classmethod
    def _split_keys(cls, value: object) -> object:
        if isinstance(value, str):
            return [k.strip() for k in value.split(",") if k.strip()]
        return value

    @field_validator("model_map", mode="before")
    @classmethod
    def _coerce_model_map(cls, value: object) -> object:
        if isinstance(value, str):
            return _parse_model_map(value)
        return value

    @model_validator(mode="after")
    def _check_store(self) -> "Settings":
        if not self.encryption_keys:
            raise ValueError("ENCRYPTION_KEYS must contain at least one Fernet key")
        return self

    # --- derived ---------------------------------------------------------
    @property
    def messages_url(self) -> str:
        return f"{self.gateway_url}/anthropic/v1/messages"

    @property
    def openai_base(self) -> str:
        return f"{self.gateway_url}/openai/v1"

    @property
    def redirect_uri(self) -> str:
        return f"{self.public_base_url}/callback"

    @property
    def cookies_secure(self) -> bool:
        return self.public_base_url.startswith("https://")

    def route_model(self, requested: str) -> tuple[Literal["messages", "openai"], str]:
        """Decide which gateway API serves ``requested`` and the name to send."""
        if requested in self.model_map:
            return "messages", self.model_map[requested]
        if "anthropic." in requested or requested in self.model_map.values():
            return "messages", requested
        return "openai", requested


@lru_cache
def get_settings() -> Settings:
    return Settings()
