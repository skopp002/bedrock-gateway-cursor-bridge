"""deploy/gateway.py without AWS: policy rendering and dry-run handling."""

import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("gateway_tool", ROOT / "deploy" / "gateway.py")
gateway = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gateway)

ENV = {"STACK_NAME": "cursor-bridge", "AWS_REGION": "us-east-1", "GATEWAY_ID": "gw_abc123",
       "OKTA_ISSUER": "https://acme.okta.com/oauth2/default/", "OKTA_CLIENT_ID": "0oabridge",
       "OKTA_AUDIENCE": "api://bedrock-gateway"}
OUTPUTS = {"TokenCallersRoleArn": "arn:aws:iam::111122223333:role/cb-TokenCallersRole-X",
           "BedrockRuntimeEndpointId": "vpce-0abc"}


class FakeSts:
    def get_caller_identity(self):
        return {"Account": "111122223333"}


@pytest.fixture
def rendered(monkeypatch):
    monkeypatch.setattr(gateway, "stack_outputs", lambda env: OUTPUTS)
    monkeypatch.setattr(gateway.boto3, "client", lambda name, **kw: FakeSts())
    return json.loads(gateway.render(ENV))


def test_policy_renders_with_stack_outputs(rendered):
    gw = rendered["gateway"]
    stmt = gw["resource_based_policy"]["Statement"][0]
    assert stmt["Resource"] == "arn:aws:bedrock:us-east-1:111122223333:gateway/gw_abc123"
    assert stmt["Condition"]["StringEquals"]["aws:SourceVpce"] == "vpce-0abc"
    auth = gw["authorizers"][0]
    assert auth["custom_jwt_authorizer"]["discovery_url"] == (
        "https://acme.okta.com/oauth2/default/.well-known/openid-configuration")
    assert auth["role_arn"] == OUTPUTS["TokenCallersRoleArn"]
    rule = auth["custom_jwt_authorizer"]["custom_claims"][0]
    assert rule["authorizing_claim_match_value"]["claim_match_value"]["match_value_string"] == "0oabridge"


def test_policy_shape_matches_what_the_bridge_needs(rendered):
    models = rendered["models"]
    aliases = [g["name"] for g in models["user_models"]["model_groups"]]
    # Cursor sends claude-* names to its own Anthropic key, never to the bridge.
    assert not [a for a in aliases if a.startswith("claude-")]
    labels = {i["label"] for i in rendered["gateway"]["authorizers"][0]["identity"]}
    for limit in models["limits"]:
        assert all(k.removeprefix("identity.") in labels
                   for k in limit["group_by"] if k.startswith("identity."))
    # Listings must be split by API so the bridge can route from them.
    assert {n["id"] for n in models["target_filtering"]} >= {
        "messages-lists-claude-only", "openai-paths-list-no-claude"}
    ids = [x["id"] for k in ("target_filtering", "limits", "routing") for x in models[k]]
    assert len(ids) == len(set(ids))


class FakeGateway:
    def __init__(self, result):
        self.result, self.calls = result, []

    def call(self, method, path="", body=None):
        self.calls.append((method, path, body))
        return self.result


def test_validate_refuses_errors_and_warnings():
    gw = FakeGateway({"errors": [{"location": "$", "message": "bad"}], "warnings": []})
    with pytest.raises(SystemExit):
        gateway.validate(gw, "{}", allow_warnings=True)
    assert gw.calls[0] == ("POST", "/policy-versions", {"policyDocument": "{}", "dryRun": True})

    warn = FakeGateway({"errors": [], "warnings": [{"location": "$.x", "message": "unserved"}]})
    with pytest.raises(SystemExit):
        gateway.validate(warn, "{}", allow_warnings=False)
    gateway.validate(warn, "{}", allow_warnings=True)


class FakeControlPlane:
    def __init__(self, gateways=(), existing_ids=()):
        self.gateways, self.existing, self.calls = list(gateways), set(existing_ids), []

    def __call__(self, region):
        return self

    def request(self, method, path, body=None, *, missing_ok=False):
        self.calls.append((method, path, body))
        if method == "GET" and path.startswith("/gateways/"):
            return {"gatewayId": path.split("/")[2]} if path.split("/")[2] in self.existing else None
        if method == "GET":
            return {"gatewaySummaries": self.gateways, "nextToken": None}
        return {"gatewayId": "gw_new123", "gatewayArn": "arn:aws:bedrock:us-east-1:1:gateway/gw_new123"}


def run_ensure(monkeypatch, tmp_path, cp, **env):
    env_file = tmp_path / "bridge.env"
    env_file.write_text("STACK_NAME=cursor-bridge\nGATEWAY_ID=\n")
    monkeypatch.setattr(gateway, "ControlPlane", cp)
    got = gateway.ensure_gateway({"STACK_NAME": "cursor-bridge", "AWS_REGION": "us-east-1",
                                  **env}, env_file)
    return got, env_file.read_text()


def test_ensure_creates_gateway_and_saves_id(monkeypatch, tmp_path):
    cp = FakeControlPlane()
    got, saved = run_ensure(monkeypatch, tmp_path, cp)
    assert got == "gw_new123" and "GATEWAY_ID=gw_new123" in saved
    method, path, body = cp.calls[-1]
    assert (method, path, body["name"]) == ("POST", "/gateways", "cursor-bridge")
    assert body["clientToken"]  # retried creates return the same gateway


def test_ensure_reuses_gateway_by_name_or_id(monkeypatch, tmp_path):
    cp = FakeControlPlane(gateways=[{"name": "cursor-bridge", "gatewayId": "gw_old1"}])
    assert run_ensure(monkeypatch, tmp_path, cp)[0] == "gw_old1"
    assert not [c for c in cp.calls if c[0] == "POST"]

    cp = FakeControlPlane(existing_ids={"gw_mine"})
    assert run_ensure(monkeypatch, tmp_path, cp, GATEWAY_ID="gw_mine")[0] == "gw_mine"

    with pytest.raises(SystemExit):
        run_ensure(monkeypatch, tmp_path, FakeControlPlane(), GATEWAY_ID="gw_gone")
