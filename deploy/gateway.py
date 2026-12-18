#!/usr/bin/env python3
"""Manage the Bedrock Gateway's policy and request logging for the Cursor bridge.

The AWS CLI and boto3 have no Bedrock Gateway commands yet (preview), so this
signs the documented control-plane REST calls with SigV4 itself.

    python deploy/gateway.py ensure            # reuse or create the gateway; saves GATEWAY_ID
    python deploy/gateway.py render            # print the policy filled in
    python deploy/gateway.py validate          # dry run: errors and warnings
    python deploy/gateway.py publish           # validate, store a version, activate it
    python deploy/gateway.py rollback 3        # activate an earlier READY version
    python deploy/gateway.py logging           # send request logs to the stack's bucket
    python deploy/gateway.py status            # active version, versions, logging

Settings come from deploy/bridge.env (STACK_NAME, AWS_REGION, GATEWAY_ID or
GATEWAY_NAME, OKTA_ISSUER, OKTA_CLIENT_ID, OKTA_AUDIENCE) and the stack's outputs.
The caller needs bedrock gateway permissions plus iam:PassRole on the token
callers role (activation) and the logs role (logging).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any

import boto3
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest

HERE = Path(__file__).resolve().parent
POLICY_TEMPLATE = HERE / "gateway-policy.json"
LOG_PREFIX = "gateway-logs"
KNOWN_KEYS = ("STACK_NAME", "AWS_REGION", "GATEWAY_ID", "GATEWAY_NAME", "OKTA_ISSUER",
              "OKTA_CLIENT_ID", "OKTA_AUDIENCE")


def load_env(path: Path) -> dict[str, str]:
    env: dict[str, str] = {}
    if path.exists():
        for line in path.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, _, value = line.partition("=")
                env[key.strip()] = value.strip().strip('"').strip("'")
    for key in {*env, *KNOWN_KEYS}:
        if os.environ.get(key):
            env[key] = os.environ[key]  # the shell overrides the file
    return env


class ControlPlane:
    """SigV4-signed calls to https://bedrock.<region>.amazonaws.com."""

    def __init__(self, region: str) -> None:
        self.region = region
        self.session = boto3.Session(region_name=region)
        self.root = f"https://bedrock.{region}.amazonaws.com"

    def request(self, method: str, path: str, body: dict[str, Any] | None = None,
                *, missing_ok: bool = False) -> Any:
        data = json.dumps(body).encode() if body is not None else None
        req = AWSRequest(method=method, url=self.root + path, data=data,
                         headers={"Content-Type": "application/json"} if data else {})
        creds = self.session.get_credentials()
        if creds is None:
            sys.exit("No AWS credentials. Run `aws login` or set AWS_PROFILE.")
        SigV4Auth(creds.get_frozen_credentials(), "bedrock", self.region).add_auth(req)
        http = urllib.request.Request(req.url, data=data, method=method,
                                      headers=dict(req.headers.items()))
        try:
            with urllib.request.urlopen(http, timeout=60) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as exc:
            if missing_ok and exc.code == 404:
                return None
            detail = exc.read().decode(errors="replace")
            sys.exit(f"{method} {path} -> HTTP {exc.code}: {detail}")
        return json.loads(raw) if raw else {}


class Gateway:
    def __init__(self, region: str, gateway_id: str) -> None:
        self.region, self.id = region, gateway_id
        self.cp = ControlPlane(region)

    def call(self, method: str, path: str = "", body: dict[str, Any] | None = None) -> Any:
        return self.cp.request(method, f"/gateways/{self.id}{path}", body)

    def active_version(self) -> str | None:
        return self.call("GET").get("activePolicyVersion")


def ensure_gateway(env: dict[str, str], env_file: Path) -> str:
    """Return the gateway to use: GATEWAY_ID if it exists, else the one named
    GATEWAY_NAME, else a new one. The ID is written back to the env file."""
    cp = ControlPlane(env["AWS_REGION"])
    gw_id = env.get("GATEWAY_ID", "")
    if gw_id and not gw_id.endswith("YOUR_ID"):
        if cp.request("GET", f"/gateways/{gw_id}", missing_ok=True) is not None:
            print(f"Using gateway {gw_id}.")
            return gw_id
        sys.exit(f"GATEWAY_ID={gw_id} does not exist in {env['AWS_REGION']}. Clear it in "
                 f"{env_file} to create one named GATEWAY_NAME.")
    name = env.get("GATEWAY_NAME") or env["STACK_NAME"]
    if not re.fullmatch(r"[A-Za-z0-9]+(-[A-Za-z0-9]+)*", name) or len(name) > 30:
        sys.exit(f"Gateway name {name!r}: 1-30 letters and digits, single hyphens between.")
    token, found = None, None
    while True:
        page = cp.request("GET", "/gateways?maxResults=100"
                          + (f"&nextToken={urllib.parse.quote(token)}" if token else ""))
        found = next((g for g in page.get("gatewaySummaries", []) if g.get("name") == name),
                     None)
        token = page.get("nextToken")
        if found or not token:
            break
    if found:
        gw_id = found["gatewayId"]
        print(f"Using existing gateway {gw_id} named {name}.")
    else:
        # Same name -> same token, so a retried create returns the same gateway.
        created = cp.request("POST", "/gateways", {
            "name": name,
            "description": "Cursor bridge: per-developer Okta access to Bedrock",
            "clientToken": hashlib.sha256(f"create-{name}".encode()).hexdigest()[:64],
            "tags": [{"key": "app", "value": "cursor-bedrock-bridge"}],
        })
        gw_id = created["gatewayId"]
        print(f"Created gateway {gw_id} ({created.get('gatewayArn')}). It serves nothing "
              "until a policy version is active.")
    _save_env(env_file, "GATEWAY_ID", gw_id)
    return gw_id


def _save_env(path: Path, key: str, value: str) -> None:
    lines = path.read_text().splitlines() if path.exists() else []
    out, done = [], False
    for line in lines:
        if line.strip().startswith(f"{key}="):
            out.append(f"{key}={value}")
            done = True
        else:
            out.append(line)
    if not done:
        out.append(f"{key}={value}")
    path.write_text("\n".join(out) + "\n")
    print(f"Saved {key}={value} to {path}.")


def stack_outputs(env: dict[str, str]) -> dict[str, str]:
    cfn = boto3.client("cloudformation", region_name=env["AWS_REGION"])
    stack = cfn.describe_stacks(StackName=env["STACK_NAME"])["Stacks"][0]
    return {o["OutputKey"]: o["OutputValue"] for o in stack.get("Outputs", [])}


def render(env: dict[str, str], policy: Path = POLICY_TEMPLATE) -> str:
    out = stack_outputs(env)
    account = boto3.client("sts", region_name=env["AWS_REGION"]).get_caller_identity()["Account"]
    values = {
        "AWS_REGION": env["AWS_REGION"],
        "ACCOUNT_ID": account,
        "GATEWAY_ID": env["GATEWAY_ID"],
        "OKTA_ISSUER": env["OKTA_ISSUER"].rstrip("/"),
        "OKTA_AUDIENCE": env.get("OKTA_AUDIENCE", "api://bedrock-gateway"),
        "OKTA_CLIENT_ID": env["OKTA_CLIENT_ID"],
        "TOKEN_CALLERS_ROLE_ARN": out["TokenCallersRoleArn"],
        "BRIDGE_VPC_ENDPOINT_ID": out["BedrockRuntimeEndpointId"],
    }
    # Only ${UPPER_CASE} names are placeholders; the policy's own "$.jwt.uid" keys
    # must pass through untouched.
    def fill(match: re.Match[str]) -> str:
        if match.group(1) not in values:
            sys.exit(f"{policy.name}: no value for ${{{match.group(1)}}}")
        return values[match.group(1)]

    text = re.sub(r"\$\{([A-Z][A-Z0-9_]*)\}", fill, policy.read_text())
    json.loads(text)  # the filled-in template must still be JSON
    return text


def validate(gw: Gateway, document: str, *, allow_warnings: bool) -> None:
    result = gw.call("POST", "/policy-versions", {"policyDocument": document, "dryRun": True})
    errors, warnings = result.get("errors") or [], result.get("warnings") or []
    for kind, items in (("ERROR", errors), ("WARNING", warnings)):
        for item in items:
            print(f"{kind} {item.get('location')}: {item.get('message')}")
    # A dry run returns 202 either way. Warnings such as "no provider serves this
    # alias's model" or "can be stored but not activated" mean a broken policy.
    if errors or (warnings and not allow_warnings):
        sys.exit("Policy refused (use --allow-warnings to accept warnings).")
    print("Policy is valid.")


def wait_ready(gw: Gateway, version: str) -> None:
    for _ in range(60):
        info = gw.call("GET", f"/policy-versions/{version}")
        status = info.get("status")
        if status == "READY":
            return
        if status == "FAILED":
            sys.exit(f"Version {version} FAILED: {info.get('statusReason')}")
        time.sleep(5)
    sys.exit(f"Version {version} still not READY after 5 minutes.")


def activate(gw: Gateway, version: str) -> None:
    current = gw.active_version()
    body: dict[str, Any] = {"activePolicyVersion": version, "clientToken": str(uuid.uuid4())}
    if current:
        body["expectedPolicyVersion"] = current  # refuse if someone else changed it
    gw.call("PATCH", "", body)
    print(f"Activated version {version} (was {current or 'none'}). "
          "Allow up to 60 seconds before every gateway host enforces it.")


def publish(gw: Gateway, document: str, *, allow_warnings: bool) -> None:
    validate(gw, document, allow_warnings=allow_warnings)
    # Same document -> same token, so a retried publish returns the same version.
    token = hashlib.sha256(document.encode()).hexdigest()[:64]
    created = gw.call("POST", "/policy-versions",
                      {"policyDocument": document, "clientToken": token})
    version = next((str(created[k]) for k in ("policyVersion", "version") if k in created), None)
    if not version:
        sys.exit(f"Could not read the new version number from: {json.dumps(created)}")
    print(f"Stored policy version {version}; waiting for READY.")
    wait_ready(gw, version)
    activate(gw, version)


def configure_logging(gw: Gateway, env: dict[str, str]) -> None:
    out = stack_outputs(env)
    gw.call("PATCH", "", {
        "loggingConfig": {"destinations": [{"s3": {
            "s3Config": {"bucketName": out["GatewayLogsBucketName"], "keyPrefix": LOG_PREFIX},
            "roleArn": out["GatewayLogsRoleArn"],
            "kmsKeyArn": out["KmsKeyArn"],
            # Metadata only: who, which model, tokens, cost, limit charges. Prompts
            # and completions stay out of the bucket.
            "invocationDataDelivery": {"textData": "DISABLED", "imageData": "DISABLED",
                                       "embeddingData": "DISABLED", "videoData": "DISABLED",
                                       "audioData": "DISABLED"},
        }}]},
        "clientToken": str(uuid.uuid4()),
    })
    saved = gw.call("GET").get("loggingConfig")
    print("Saved loggingConfig:", json.dumps(saved, indent=2))


def status(gw: Gateway) -> None:
    info = gw.call("GET")
    versions = gw.call("GET", "/policy-versions?maxResults=20").get("policyVersionSummaries", [])
    print(json.dumps({"activePolicyVersion": info.get("activePolicyVersion"),
                      "loggingConfig": info.get("loggingConfig"),
                      "recentVersions": versions}, indent=2, default=str))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--env-file", type=Path, default=HERE / "bridge.env")
    parser.add_argument("--allow-warnings", action="store_true")
    parser.add_argument("--policy", type=Path, default=POLICY_TEMPLATE,
                        help="policy template to render (default: deploy/gateway-policy.json)")
    sub = parser.add_subparsers(dest="cmd", required=True)
    for name in ("ensure", "render", "validate", "publish", "logging", "status"):
        sub.add_parser(name)
    sub.add_parser("rollback").add_argument("version")
    args = parser.parse_args()

    env = load_env(args.env_file)
    required = ["STACK_NAME", "AWS_REGION"] + ([] if args.cmd == "ensure" else
                                               ["GATEWAY_ID", "OKTA_ISSUER", "OKTA_CLIENT_ID"])
    missing = [k for k in required if not env.get(k)]
    if missing:
        sys.exit(f"Set {', '.join(missing)} in {args.env_file}")
    if args.cmd == "ensure":
        ensure_gateway(env, args.env_file)
        return
    gw = Gateway(env["AWS_REGION"], env["GATEWAY_ID"])

    if args.cmd == "render":
        print(render(env, args.policy))
    elif args.cmd == "validate":
        validate(gw, render(env, args.policy), allow_warnings=args.allow_warnings)
    elif args.cmd == "publish":
        publish(gw, render(env, args.policy), allow_warnings=args.allow_warnings)
    elif args.cmd == "rollback":
        wait_ready(gw, args.version)
        activate(gw, args.version)
    elif args.cmd == "logging":
        configure_logging(gw, env)
    elif args.cmd == "status":
        status(gw)


if __name__ == "__main__":
    main()
