import pytest
from cryptography.fernet import Fernet
from pydantic import ValidationError

from app.settings import Settings, _parse_model_map
from tests.conftest import GATEWAY, make_settings


def test_parse_model_map_keeps_dated_ids():
    assert _parse_model_map(
        "fast:us.anthropic.claude-haiku-4-5, smart:us.anthropic.claude-sonnet-4-5-20250929-v1:0"
    ) == {
        "fast": "us.anthropic.claude-haiku-4-5",
        "smart": "us.anthropic.claude-sonnet-4-5-20250929-v1:0",
    }


def test_model_map_rejects_claude_prefix():
    with pytest.raises(ValueError, match="claude-"):
        _parse_model_map("claude-haiku:us.anthropic.claude-haiku-4-5")


def test_settings_load_from_environment(monkeypatch):
    """Regression: pydantic-settings used to JSON-decode MODEL_MAP and crash at startup."""
    monkeypatch.setenv("GATEWAY_URL", GATEWAY + "/anthropic/v1/messages")
    monkeypatch.setenv("OKTA_ISSUER", "https://example.okta.com/oauth2/default/")
    monkeypatch.setenv("OKTA_CLIENT_ID", "0oa")
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://bridge.example.com/")
    monkeypatch.setenv("ENCRYPTION_KEYS", f"{Fernet.generate_key().decode()},"
                                          f"{Fernet.generate_key().decode()}")
    monkeypatch.setenv("MODEL_MAP", "a:us.anthropic.claude-haiku-4-5,b:global.anthropic.x")
    monkeypatch.setenv("OKTA_CLIENT_SECRET", "s")
    monkeypatch.setenv("DYNAMODB_TABLE", "t")
    s = Settings(_env_file=None)
    assert s.model_map == {"a": "us.anthropic.claude-haiku-4-5", "b": "global.anthropic.x"}
    assert s.gateway_url == GATEWAY
    assert s.messages_url == GATEWAY + "/anthropic/v1/messages"
    assert s.openai_base == GATEWAY + "/openai/v1"
    assert s.okta_issuer == "https://example.okta.com/oauth2/default"
    assert s.redirect_uri == "https://bridge.example.com/callback"
    assert len(s.encryption_keys) == 2


@pytest.mark.parametrize("url", [
    "https://example.com/gateway/gw_x",
    "https://bedrock-runtime.us-east-1.amazonaws.com/model/x/invoke",
    "http://bedrock-runtime.us-east-1.amazonaws.com/gateway/gw_x",
])
def test_rejects_non_gateway_urls(url):
    with pytest.raises(ValidationError):
        make_settings(gateway_url=url)


def test_rejects_okta_org_authorization_server():
    with pytest.raises(ValidationError, match="custom"):
        make_settings(okta_issuer="https://example.okta.com")


@pytest.mark.parametrize("missing", ["dynamodb_table", "okta_client_secret"])
def test_required_settings(missing):
    with pytest.raises(ValidationError):
        make_settings(**{missing: ""})


def test_route_model():
    s = make_settings(model_map={"fast": "us.anthropic.claude-haiku-4-5",
                                 "eng": "claude-eng-default"})
    assert s.route_model("fast") == ("messages", "us.anthropic.claude-haiku-4-5")
    assert s.route_model("eng") == ("messages", "claude-eng-default")
    assert s.route_model("global.anthropic.claude-opus-4-8") == (
        "messages", "global.anthropic.claude-opus-4-8")
    assert s.route_model("openai.gpt-oss-120b") == ("openai", "openai.gpt-oss-120b")
