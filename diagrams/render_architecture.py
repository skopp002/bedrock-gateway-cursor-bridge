#!/usr/bin/env python3
"""Render architecture.png: what is deployed and what talks to what.

    python3 diagrams/render_architecture.py

Ground truth: app/main.py (routes, gateway calls), app/sessions.py + app/okta.py
(refresh), app/store.py (DynamoDB), app/catalog.py (per-developer listings),
deploy/bridge.yaml (ALB/WAF, Fargate, VPC endpoint, roles, log bucket, trail,
dashboard), deploy/gateway-policy.json (CUSTOM_JWT, aliases, filtering, limits).
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from diagram_lib import CAT, Edge, Node, Spec, Zone, render  # noqa: E402

CAT["okta"] = "#00297a"
CAT["cursor"] = "#111111"

# Columns 0-2: outside AWS. Columns 3-7: the customer's AWS account.
# Row 1 is the inference path, read left to right.
NODES = {
    "DEV":     Node(0, 1, "user.png", "Developer", "builds with Cursor", "user"),
    "IDE":     Node(1, 1, "client.png", "Cursor IDE",
                    "OpenAI API Key = personal bgw_ token; base URL = bridge /v1",
                    "cursor"),
    "CURSOR":  Node(2, 1, "Cursor", "Cursor cloud",
                    "Cursor sends custom-base-URL requests from its servers",
                    "cursor"),
    "OKTA":    Node(2, 0, "Okta", "Okta custom authorization server",
                    "OIDC sign-in, refresh tokens, JWKS", "okta"),

    "ALB":     Node(3, 1, "elb.png", "Application Load Balancer",
                    "HTTPS (ACM) + AWS WAF rate rule", "network"),
    "BRIDGE":  Node(4, 1, "fargate.png", "Bridge on ECS Fargate",
                    "OpenAI \u21c4 Messages; routes by the developer's gateway model list",
                    "compute"),
    "VPCE":    Node(5, 1, "vpc-endpoint.png", "bedrock-runtime endpoint",
                    "PrivateLink; the only source the gateway admits", "network"),
    "SECRETS": Node(3, 2, "secrets-manager.png", "Secrets Manager",
                    "Okta client secret, encryption keys", "security"),
    "DDB":     Node(4, 2, "dynamodb.png", "DynamoDB sessions",
                    "hashed bgw_ tokens, encrypted Okta tokens; KMS CMK", "database"),

    "GW":      Node(6, 1, "bedrock.png", "Bedrock Gateway",
                    "policy: Okta JWT, aliases, team filters, limits, retries", "ml"),
    "ROLE":    Node(5, 2, "iam-role.png", "IAM TokenCallersRole",
                    "which models Okta callers may run", "security"),
    "LOGS":    Node(6, 2, "s3.png", "S3 gateway request logs",
                    "per request: caller_id, team, model, tokens, USD", "storage"),
    "TRAIL":   Node(6, 0, "cloudtrail.png", "CloudTrail data events",
                    "gateway calls; JWT sub per event", "mgmt"),
    "CW":      Node(7, 0, "cloudwatch.png", "CloudWatch dashboard",
                    "requests, refusals, limit use, tokens", "mgmt"),
    "MODELS":  Node(7, 1, "bedrock.png", "Amazon Bedrock models",
                    "via us. inference profiles: Claude (Messages), GPT (OpenAI)", "ml"),
}

EDGES = [
    Edge("DEV", "IDE", "chat / agent", nudge_y=0.12, step=2),
    Edge("IDE", "CURSOR", "request + bgw_ token", nudge_y=0.12, step=3),
    Edge("CURSOR", "ALB", "HTTPS /v1/chat/completions", nudge_y=0.12, step=4),
    Edge("ALB", "BRIDGE", "forward", nudge_y=0.12, step=5),
    Edge("BRIDGE", "VPCE", "user's Okta token", nudge_y=0.12, step=8),
    Edge("VPCE", "GW", "private", nudge_y=0.12, step=9),
    Edge("GW", "MODELS", "alias \u2192 model", nudge_y=0.12, step=12),

    Edge("BRIDGE", "DDB", "look up session", nudge_x=0.55, step=6),
    Edge("BRIDGE", "SECRETS", "secrets fetched at task start", style="dashed",
         nudge_x=-0.70, nudge_y=-0.10, step=0),
    Edge("GW", "ROLE", "acts as role", style="dashed", nudge_x=-0.10, nudge_y=0.10, step=11),
    Edge("GW", "LOGS", "request records", style="dashed", nudge_x=0.55, step=13),
    Edge("GW", "TRAIL", "data events", style="dashed", nudge_x=0.45, step=14),
    Edge("GW", "CW", "metrics", style="dashed", nudge_x=0.20, nudge_y=0.10, step=15),
    Edge("BRIDGE", "OKTA", "refresh token \u2192 new access token", style="dashed",
         nudge_x=0.10, nudge_y=0.12, step=7),
    Edge("GW", "OKTA", "verify JWT (JWKS)", style="dashed", curve=0.24,
         nudge_x=1.10, nudge_y=0.80, step=10),
    Edge("DEV", "OKTA", "one-time sign-in via bridge /login", style="dashed",
         nudge_x=-0.55, nudge_y=0.25, step=1),
]

ZONES = [
    Zone(["DEV", "IDE"], "Developer laptop", CAT["ext"], pad=0.28, dash=(0, (3, 3))),
    Zone(["CURSOR"], "Cursor (SaaS)", CAT["ext"], pad=0.28, dash=(0, (3, 3))),
    Zone(["OKTA"], "Customer IdP", CAT["okta"], pad=0.28, dash=(0, (3, 3))),
    Zone(["ALB", "BRIDGE", "VPCE", "SECRETS", "DDB", "GW", "ROLE", "LOGS", "TRAIL", "CW",
          "MODELS"],
         "AWS account  \u00b7  us-east-1", "#232f3e", pad=0.55, dash=(0, (7, 4)),
         contains_others=True),
    Zone(["GW", "MODELS"], "Amazon Bedrock", CAT["ml"], pad=0.22),
]

SPEC = Spec(
    title="Cursor \u2192 Amazon Bedrock Gateway, per developer (Okta)",
    subtitle="Deployed components. Every request reaches the gateway under the "
             "developer's own Okta identity.",
    nodes=NODES,
    edges=EDGES,
    zones=ZONES,
    inside_cols={3, 4, 5, 6, 7},
    icon_dir=os.path.join(HERE, "icons"),
    col_w=1.95,
    cx={0: 1.10, 1: 3.30, 2: 6.15, 3: 8.95, 4: 11.25, 5: 13.55, 6: 15.95, 7: 18.35},
    cy={0: 6.70, 1: 4.20, 2: 1.70},
    legend=[
        ("solid", "#232f3e", "inference request path (response streams back the same way)"),
        ("dashed", CAT["ext"], "identity / credential hop, not the request path"),
        ("solid", "#ffffff", "numbers: order for one request (0 = at task start, 1 = once per developer, 7 = only near token expiry)"),
    ],
    note=(
        "Notes:\n"
        "\u2022  Bedrock Gateway, not the bridge, verifies identity: it checks each Okta "
        "access token against Okta's JWKS, so the bridge can only forward tokens Okta "
        "issued to a signed-in developer.\n"
        "\u2022  The gateway policy governs everything: per-developer limits keyed on the "
        "Okta uid (caller_id = \\$.jwt.uid), per-team limits and model access (team = \\$.jwt.team), "
        "and the alias catalog each developer is listed.\n"
        "\u2022  The bridge routes from the developer's own gateway listings: Messages names "
        "are translated, OpenAI names pass through; limit and retry headers go back to Cursor.\n"
        "\u2022  Deactivating a user in Okta cuts access at their next token refresh."
    ),
)

if __name__ == "__main__":
    raise SystemExit(render(SPEC, os.path.join(HERE, "architecture.png")))
