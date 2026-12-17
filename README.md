# Bedrock Gateway ↔ Cursor bridge (per-user, Okta)

Use Claude in **Cursor** through **Amazon Bedrock Gateway** while keeping the gateway's
per-user governance: each developer's requests reach the gateway under their own
Okta identity, so per-user spend limits, model access rules and attribution apply.

## Diagrams

**Setup:** what's deployed and what talks to what.

![Architecture](diagrams/architecture.png)

**Developer view:** one-time Okta sign-in, then every chat or agent request from Cursor.

![Developer flow](diagrams/developer-flow.png)

Regenerate after any change (the scripts refuse to write a PNG that fails their checks):
`python3 diagrams/render_architecture.py && python3 diagrams/render_developer_flow.py`
(needs `matplotlib`).

## Why a bridge is needed

Cursor's model settings offer three ways to reach a provider. Only one can point at a gateway:

| Cursor setting | Fields | Reaches Bedrock Gateway? |
| --- | --- | --- |
| AWS Bedrock | Access key, secret, region | **No.** There's no endpoint field; Cursor calls Bedrock directly, so the gateway never sees the request. |
| Anthropic API Key | Key only | **No.** There's no base URL; every model named `claude-*` goes to Anthropic. |
| OpenAI API Key + Override OpenAI Base URL | Key, base URL | **Yes**, but Bedrock Gateway serves Claude only on its Anthropic Messages path (`/anthropic/v1/messages`), not on `/openai`, and it doesn't translate between them. |

The bridge is that missing translator. It also solves identity: Cursor's API-key field holds one
static string, but Okta access tokens expire hourly. Each developer signs in to Okta once and
pastes a long-lived **bridge token**. The bridge keeps that developer's Okta refresh token and
forwards a fresh Okta **access token** with every request.

```
               one-time sign-in (browser)
Developer ───► bridge /login ──► Okta (OIDC + PKCE, offline_access) ──► bridge shows bgw_… token

               every request
Cursor ──(bgw_… token)──► bridge ──(that developer's Okta access token)──► Bedrock Gateway
                          │ look up session, refresh if needed         │ CUSTOM_JWT authorizer
                          │ Claude: OpenAI ⇄ Messages translation      │ verifies token with Okta
                          │ others: forwarded unchanged to /openai     │ caller_id = Okta uid
                                                                       │ per-user limits, routing
```

**Trust model**
- The bridge holds **no AWS credentials** and cannot invent identities. The gateway checks every
  token against Okta's signing keys, and the bridge only forwards tokens Okta issued to a user who signed in.
- **Okta stays in control.** Deactivate a user in Okta and their next refresh fails, so they lose
  access within one access-token lifetime. Okta sign-on policies (MFA, session lifetime) still apply.
- **What the bridge stores:** SHA-256 hashes of bridge tokens, plus Okta tokens encrypted with
  Fernet. If the bridge is breached, an attacker can act as users who signed in, but only against
  the gateway (the audience restricts it), the activity is still attributed to those users, and Okta can revoke it.

## Request routing

| Cursor model name | Gateway path | Translation |
| --- | --- | --- |
| An alias in `MODEL_MAP` (e.g. `bedrock-claude-sonnet`) | `/anthropic/v1/messages` | Chat Completions ⇄ Messages, including tools, streaming, images and usage |
| Any name containing `anthropic.` (e.g. `us.anthropic.claude-haiku-4-5`) | `/anthropic/v1/messages` | same |
| Anything else (e.g. `openai.gpt-oss-120b`) | `/openai/v1/chat/completions` or `/responses` | none (body forwarded byte-for-byte) |

Because Cursor's base URL override covers **every** model that uses the OpenAI key, the
passthrough means non-Claude models are governed per user too.

## Setup

### 1. Okta
1. **Security → API → Authorization Servers**: use a **custom** authorization server
   (e.g. `default`). The org authorization server's tokens can't be validated by the gateway.
   - Audience: `api://bedrock-gateway` (any value; it must match the gateway policy).
   - Scope: add `bedrock.invoke`.
   - Access policy rule: allow **Authorization Code** and **Refresh Token** grants, and the
     scopes `openid offline_access bedrock.invoke`. Set the refresh token lifetime; it decides how
     often developers sign in again. Access token lifetime: 1 hour is fine.
2. **Applications → Create App Integration → OIDC → Web Application**
   - Sign-in redirect URI: `https://<bridge-host>/callback`
   - Grant types: Authorization Code and Refresh Token. Turn on refresh token rotation with a
     grace period of 30 s or more (bridge tasks may refresh the same user concurrently).
   - Assign the people or groups allowed to use Claude in Cursor.
   - Note the **client ID** and **client secret**.
3. *(Optional, for per-team limits)* Add a single-valued access-token claim such as `department`.
   Don't map `groups` to a label: Okta always includes "Everyone", and the gateway rejects
   labels with more than one value.

### 2. Bedrock Gateway (preview)
1. Create the IAM role that token callers act as:
   - Trust policy: `examples/gateway-token-callers-role.trust.json`
   - Permissions: `examples/gateway-token-callers-role.permissions.json`. List every
     inference profile and foundation model you allow. `bedrock:CallWithBearerToken` with
     `BearerTokenType = CUSTOM_JWT` is required.
2. Edit `examples/gateway-policy.okta.json`: the gateway ARN, Okta discovery URL, audience, the
   bridge app's **client ID** in the `cid` claim rule (so only the bridge's tokens are accepted),
   `role_arn`, and the limits.
3. Check the labels with `SimulateGatewayPolicy` (`credentialType: JWT`), then create and activate the policy version.
   The principal that activates it needs `iam:PassRole` on the role.
   - `CUSTOM_JWT` works only in Regions where Amazon Bedrock AgentCore Identity is available.
   - Every declared label is mandatory. A token without `uid` (or `department`, if you add it) gets
     `403 gateway_identity_claim_missing`.

### 3. Bridge on Amazon ECS (Fargate) behind an HTTPS ALB
Cursor sends custom-base-URL requests from Cursor's servers, so the bridge must be at a
public HTTPS URL; `localhost` won't work from Cursor.

1. **DynamoDB table** `cursor-bridge-sessions`: partition key `pk` (String), TTL on attribute
   `ttl`, server-side encryption with a customer-managed KMS key.
2. **Secrets Manager:** `OKTA_CLIENT_SECRET`, and `ENCRYPTION_KEYS` (generate with
   `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`).
   To rotate, prepend a new key; old keys keep decrypting.
3. **Image:** `docker build -t cursor-bridge .`, then push to ECR.
4. **ECS service:** two or more tasks, port 4000, env vars from `.env.example`, secrets from step 2.
   - Task role: `dynamodb:GetItem`, `PutItem` and `DeleteItem` on the table, plus `kms:Decrypt`
     and `kms:GenerateDataKey` on its key. It needs no Bedrock permissions.
   - ALB: HTTPS listener with an ACM certificate for `PUBLIC_BASE_URL`, health check `GET /health`,
     idle timeout of 600 s or more (agent streams run long), AWS WAF rate-based rule.
- **`MODEL_MAP`:** take the right-hand IDs from the gateway's own model list. Some models are
  served only under dated IDs (e.g. `us.anthropic.claude-sonnet-4-5-20250929-v1:0`). Aliases may
  not start with `claude-`, because Cursor sends those names to its Anthropic key.

### 4. Each developer, in Cursor
1. Open `https://<bridge-host>/login` and sign in with Okta. Copy the `bgw_…` token (it's shown once).
2. **Cursor → Settings → Models**
   - **OpenAI API Key → API Key:** paste the token, then turn **Use OpenAI API Key** on.
   - **Override OpenAI Base URL:** on, with Base URL `https://<bridge-host>/v1`.
   - **Anthropic API Key:** leave empty. **AWS Bedrock:** leave off.
   - Add the alias names (e.g. `bedrock-claude-sonnet`) as custom models and select one.
3. When Okta ends the session, Cursor shows a 401 telling the developer to sign in again.

Check it from a shell: `BRIDGE_TOKEN=bgw_… BASE_URL=https://<bridge-host> ./scripts/smoke_test.sh`

## Endpoints

| Method and path | Auth | Purpose |
| --- | --- | --- |
| `GET /` , `GET /login`, `GET /callback` | browser | Okta sign-in; shows the bridge token and Cursor instructions |
| `POST /v1/chat/completions` | bridge token | Claude via Messages, others passed through |
| `POST /v1/responses` | bridge token | non-Claude models only, passed through |
| `GET /v1/models` | bridge token | `MODEL_MAP` aliases plus the gateway's per-user list (minus `claude-*` names) |
| `GET /v1/session` | bridge token | who the token belongs to |
| `POST /v1/session/revoke` | bridge token | delete the session and revoke the refresh token at Okta |
| `GET /health` | none | liveness |

## Translation details (Claude)

- **Sampling and forced tools:** current Claude models return 400 for `temperature`/`top_p`
  and for forced `tool_choice` (`required` or a named function), so the bridge never sends
  sampling parameters and turns forced choice into `auto`. `tool_choice: "none"` and
  `parallel_tool_calls: false` are mapped.
- **Messages:** `system` and `developer` messages become `system`. Empty text is dropped, since
  the API rejects it. Parallel tool results go back in one user message. `max_completion_tokens`
  is honored; the default is 16000.
- **Images:** base64 data URLs become image blocks. Remote image URLs become a text placeholder,
  because the bridge doesn't fetch them.
- **Streaming:** text and tool-call deltas are forwarded; thinking blocks aren't exposed.
  `stream_options.include_usage` adds a final usage chunk. A gateway error before the first byte
  (401/403/429…) comes back with its real status code, not inside a 200 stream.
- **Stop reasons:** `refusal` maps to `finish_reason: "content_filter"`.

## Limits and known gaps

- Bedrock Gateway is in preview; verify the policy fields against the current docs before going to production.
- Claude via the Responses API isn't translated; Cursor uses Chat Completions for custom models.
- Request rate limiting is done by the ALB's WAF; spend and model limits are done per user by the gateway.

## Layout

| Path | Role |
| --- | --- |
| `app/main.py` | FastAPI app: sign-in routes, routing, gateway calls, streaming |
| `app/translate.py` | Chat Completions ⇄ Anthropic Messages (+ `StreamTranslator`) |
| `app/sessions.py` | bridge token → fresh Okta access token (refresh, rotation, revoke) |
| `app/okta.py` | OIDC discovery, authorization code + PKCE, refresh, revoke |
| `app/store.py` | DynamoDB session store, Fernet encryption |
| `app/settings.py` | env config and validation |
| `examples/` | gateway `CUSTOM_JWT` policy, token-caller IAM role |

## Docs
- [Send requests through a gateway](https://docs.aws.amazon.com/bedrock/latest/userguide/gateway-send-requests.html)
- [Authenticate callers to a gateway](https://docs.aws.amazon.com/bedrock/latest/userguide/gateway-authentication.html)
- [Gateway policy reference](https://docs.aws.amazon.com/bedrock/latest/userguide/gateway-policy-reference.html)
