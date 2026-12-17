#!/usr/bin/env python3
"""Render architecture.png: what is deployed and what talks to what.

    python3 diagrams/render_architecture.py

Ground truth: app/main.py (routes, gateway calls), app/sessions.py + app/okta.py
(refresh), app/store.py (DynamoDB), examples/*.json (CUSTOM_JWT policy, role),
README "Setup" (ECS Fargate + ALB/WAF, Secrets Manager).
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from diagram_lib import CAT, Edge, Node, Spec, Zone, render  # noqa: E402

CAT["okta"] = "#00297a"
CAT["cursor"] = "#111111"

# Columns 0-2: outside AWS. Columns 3-6: the customer's AWS account.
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
                    "OpenAI \u21c4 Messages translation; holds no AWS credentials",
                    "compute"),
    "SECRETS": Node(3, 2, "secrets-manager.png", "Secrets Manager",
                    "Okta client secret, encryption keys", "security"),
    "DDB":     Node(4, 2, "dynamodb.png", "DynamoDB sessions",
                    "hashed bgw_ tokens, encrypted Okta tokens; KMS CMK", "database"),

    "GW":      Node(5, 1, "bedrock.png", "Bedrock Gateway",
                    "CUSTOM_JWT authorizer, per-user limits by Okta uid", "ml"),
    "ROLE":    Node(5, 2, "iam-role.png", "IAM role GatewayTokenCallers",
                    "which models token callers may run", "security"),
    "MODELS":  Node(6, 1, "bedrock.png", "Amazon Bedrock models",
                    "Claude (Messages API) and other models (OpenAI API)", "ml"),
}

EDGES = [
    Edge("DEV", "IDE", "chat / agent", nudge_y=0.12),
    Edge("IDE", "CURSOR", "request + bgw_ token", nudge_y=0.12),
    Edge("CURSOR", "ALB", "HTTPS /v1/chat/completions", nudge_y=0.12),
    Edge("ALB", "BRIDGE", "forward", nudge_y=0.12),
    Edge("BRIDGE", "GW", "user's Okta access token", nudge_y=0.12),
    Edge("GW", "MODELS", "invoke as the user", nudge_y=0.12),

    Edge("BRIDGE", "DDB", "look up session", nudge_x=0.55),
    Edge("BRIDGE", "SECRETS", "secrets fetched at task start", style="dashed",
         nudge_x=-0.70, nudge_y=-0.10),
    Edge("GW", "ROLE", "acts as role", style="dashed", nudge_x=0.45),
    Edge("BRIDGE", "OKTA", "refresh token \u2192 new access token", style="dashed",
         nudge_x=0.10, nudge_y=0.12),
    Edge("GW", "OKTA", "verify JWT (JWKS)", style="dashed", curve=0.18,
         nudge_x=1.10, nudge_y=0.80),
    Edge("DEV", "OKTA", "one-time sign-in via bridge /login", style="dashed",
         nudge_x=-0.55, nudge_y=0.25),
]

ZONES = [
    Zone(["DEV", "IDE"], "Developer laptop", CAT["ext"], pad=0.28, dash=(0, (3, 3))),
    Zone(["CURSOR"], "Cursor (SaaS)", CAT["ext"], pad=0.28, dash=(0, (3, 3))),
    Zone(["OKTA"], "Customer IdP", CAT["okta"], pad=0.28, dash=(0, (3, 3))),
    Zone(["ALB", "BRIDGE", "SECRETS", "DDB", "GW", "ROLE", "MODELS"],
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
    inside_cols={3, 4, 5, 6},
    icon_dir=os.path.join(HERE, "icons"),
    col_w=1.95,
    cx={0: 1.10, 1: 3.30, 2: 6.15, 3: 8.95, 4: 11.25, 5: 13.75, 6: 16.05},
    cy={0: 6.70, 1: 4.20, 2: 1.70},
    legend=[
        ("solid", "#232f3e", "inference request path (response streams back the same way)"),
        ("dashed", CAT["ext"], "identity / credential hop, not the request path"),
    ],
    note=(
        "Notes:\n"
        "\u2022  Bedrock Gateway, not the bridge, verifies identity: it checks each Okta "
        "access token against Okta's JWKS, so the bridge can only forward tokens Okta "
        "issued to a signed-in developer.\n"
        "\u2022  Per-developer spend limits and model rules are keyed on the Okta uid "
        "(label caller_id = $.jwt.uid). Deactivating a user in Okta cuts access at "
        "their next token refresh.\n"
        "\u2022  Claude models are translated to the gateway's Anthropic Messages API; "
        "all other models pass through unchanged to its OpenAI API."
    ),
)

if __name__ == "__main__":
    raise SystemExit(render(SPEC, os.path.join(HERE, "architecture.png")))
