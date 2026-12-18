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

## What Bedrock Gateway does here

The bridge is deliberately thin: it translates the API and carries identity. Everything
that governs a request is in the gateway policy (`deploy/gateway-policy.json`), which
`deploy/gateway.py` dry-runs, stores as a version and activates.

| Gateway feature | How this solution uses it |
| --- | --- |
| `CUSTOM_JWT` authorizer | Verifies each developer's Okta access token. The `cid` claim rule accepts only the bridge app's tokens. Labels: `caller_id` = Okta `uid`, `team` = a single-valued Okta claim. |
| Model aliases (`user_models.model_groups`) | The catalog Cursor shows: `bedrock-sonnet`, `bedrock-haiku`, `bedrock-gpt`. Repoint an alias in a new policy version and every developer moves within about 60 s, with no Cursor change. Passthrough is off, so developers can only send these names. |
| Per-caller model listings | The bridge reads `/anthropic/v1/models` and `/openai/v1/models` **with the developer's own token**. These lists are its routing table and `/v1/models`, and each lists only what the policy lets that developer use. It also clamps `max_tokens` to the listed ceiling. |
| `target_filtering` | Two nodes split the listings by API (Claude only on Messages, no Claude on the OpenAI paths) so the bridge can route from them. A third, `contractors-haiku-only`, is an example of per-team model access. |
| Limits | Per developer: $50/day, $500/month, 120 requests/minute. Per team: $10,000/month ($1,000 for `contractor`). A request needs room in every limit. |
| Retries | `bedrock-us` retries a capacity refusal at stream start (529) once. |
| Refusal and limit headers | `retry-after`, `x-should-retry`, `x-amzn-gateway-*` (limit name, remaining, reset) and `x-amzn-requestid` are passed back to Cursor. On a used-up daily cap, Cursor's OpenAI client sees `x-should-retry: false` and stops retrying. The error's `code` is the gateway's refusal code (for example `gateway_spending_limit_exceeded`). |
| Resource-based policy + PrivateLink | The bridge reaches the gateway through a `bedrock-runtime` interface endpoint. The policy admits Okta callers only when `aws:SourceVpce` is that endpoint, so a leaked access token is useless anywhere else. |
| Request logging | One record per request in S3 (KMS): `bedrock.identity.caller_id` / `team`, requested and served model, tokens, **cost in USD**, refusal code and each limit charged. Prompts and completions are **not** delivered. Query with Athena. |
| CloudTrail data events | `AWS::Bedrock::Gateway` data events for this gateway; for Okta callers `additionalEventData.jwt.claims.sub` names the developer. |
| CloudWatch metrics | Dashboard: requests by model, refusals by reason, limit utilization and refusals, tokens (including cache reads and writes), p90 latency. Metrics carry no caller dimension; per-developer views come from the logs. |
| Prompt caching | The bridge adds cache breakpoints after the system prompt and the latest turn (`PROMPT_CACHE=5m` or `1h`), so each agent step re-reads the conversation from cache. That cost reduction shows up in the gateway's spend limits. |

**What the gateway can't do yet, by design of the preview:**
- **No failover on Messages.** Failover and circuit breakers apply to the Responses API only.
  Claude traffic gets the same-model 529 retry and nothing else. For capacity headroom, change
  the provider's `geo` to `global` (the only cross-Region lever).
- **No token caps.** Limits are USD spend or request counts; `"unit": "tokens"` is refused.
- **Spend is charged after the response,** so a dollar limit can be overrun by one request;
  the next request is refused until the balance refills.
- **No CloudFormation resource** for the gateway or its policy, and no AWS CLI commands.
  `deploy/gateway.py` signs the documented REST calls itself.

## Request routing

| Cursor model name | Gateway path | Translation |
| --- | --- | --- |
| Listed for this developer on `/anthropic/v1/models` (e.g. `bedrock-sonnet`) | `/anthropic/v1/messages` | Chat Completions ⇄ Messages, including tools, streaming, images, usage and cache breakpoints |
| Listed on `/openai/v1/models` (e.g. `bedrock-gpt`) | `/openai/v1/chat/completions` or `/responses` | none (body forwarded byte-for-byte) |
| Not listed | by name: `anthropic.` → Messages, else OpenAI | the gateway answers with its own refusal |

The model name is sent to the gateway as-is; the gateway resolves the alias. Because Cursor's
base URL override covers **every** model that uses the OpenAI key, non-Claude models are
governed per user too. Alias names must not start with `claude-`: Cursor sends those to its
Anthropic key, so the bridge never sees them (it drops them from `/v1/models` and logs a warning).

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
3. **Authorization server → Claims → Add claim** `team` (access token, always included),
   value e.g. `user.department != null ? user.department : "unassigned"`. It must always
   have exactly one value: every declared label is mandatory (`403
   gateway_identity_claim_missing` otherwise). Don't map `groups` to a label: Okta always
   includes "Everyone", and the gateway rejects labels with more than one value.

### 2. Bedrock Gateway (preview)
1. Create the gateway in the Region (console or `CreateGateway`) and put its ID in
   `deploy/bridge.env` as `GATEWAY_ID`. `CUSTOM_JWT` works only in Regions where Amazon
   Bedrock AgentCore Identity is available. The stack's IAM roles trust only this gateway.
2. Review `deploy/gateway-policy.json`: aliases (check the model IDs against your account;
   some models are served only under dated IDs), team filters and limits. `${...}` placeholders
   are filled from `bridge.env` and the stack outputs; don't edit those.
3. `deploy.sh` publishes it after the stack is up. You can also run the steps yourself:

```bash
python deploy/gateway.py render     # the policy as it will be sent
python deploy/gateway.py validate   # dry run; any error or warning fails
python deploy/gateway.py publish    # validate, store a version, wait for READY, activate
python deploy/gateway.py logging    # request records to the stack's S3 bucket
python deploy/gateway.py status     # active version, recent versions, logging
python deploy/gateway.py rollback 3 # activate an earlier version
```

   Activation is conditional on the version you expect to be active, so a concurrent
   change isn't overwritten. The principal needs the gateway permissions plus `iam:PassRole`
   on `TokenCallersRole` and `GatewayLogsRole`. Keep every limit (same `id`) in every version
   you activate: removing one, or changing its `id`, `group_by` or period, resets its balances.

### 3. Bridge on Amazon ECS (Fargate) behind an HTTPS ALB
Cursor sends custom-base-URL requests from Cursor's servers, so the bridge must be at a
public HTTPS URL; `localhost` won't work from Cursor.

`deploy/bridge.yaml` (CloudFormation) creates everything in one stack:

| Resource | Details |
| --- | --- |
| DynamoDB session table | key `pk`, TTL on `ttl`, on-demand, point-in-time recovery, encrypted with the stack's KMS key, deletion protection |
| KMS key | rotation on; encrypts the table, both secrets and the logs |
| Secrets Manager | Okta client secret (set by `deploy.sh`), Fernet encryption key (generated) |
| ECR repository | immutable tags, scan on push, keeps the last 20 images |
| ECS Fargate service | 2 ARM64 tasks in private subnets, read-only root filesystem, rolls back automatically on failed deploys |
| ALB | internet-facing, HTTPS only (TLS 1.2/1.3), ACM certificate validated in your hosted zone, Route 53 alias record, 900 s idle timeout for long agent streams, deletion protection |
| AWS WAF | API rate limit **per developer token** (Cursor traffic all comes from Cursor's IPs, so per-IP limits would throttle everyone), per-IP limit on `/login` and `/callback`, AWS IP-reputation list. No body-inspecting rule sets, because they would block large code payloads. |
| IAM | execution role: pull this image, write this log group, read these two secrets. Task role: this table only, **no Bedrock permissions** |
| `bedrock-runtime` interface endpoint | private DNS, in the private subnets, HTTPS from the tasks only; its ID is the `aws:SourceVpce` the gateway policy requires |
| `TokenCallersRole` | the `CUSTOM_JWT` authorizer's `role_arn`, trusted only by this gateway: `InvokeModel` on `InvokableModelIds` (default `anthropic.claude-*,openai.gpt-*`) and `CallWithBearerToken` for `CUSTOM_JWT` |
| Gateway request logs | S3 bucket (KMS, versioned, TLS only, expiry `GatewayLogRetentionDays`) and the role Bedrock assumes to write this gateway's prefix |
| CloudTrail | trail with data events for this gateway only (no management events), to its own KMS-encrypted bucket, log file validation on |
| CloudWatch dashboard | gateway requests, refusals, limit utilization, tokens, latency |

You need an existing VPC with public subnets (for the ALB) and private subnets with a NAT
gateway (for the tasks), plus a Route 53 public hosted zone for the bridge's hostname. The VPC
needs DNS hostnames and DNS support on, and must not already have a `bedrock-runtime`
endpoint with private DNS (use that one's ID in the policy instead, and remove the stack's).

```bash
cp deploy/bridge.env.example deploy/bridge.env      # fill in VPC, subnets, domain, gateway, Okta
./deploy/deploy.sh plan                             # change set + policy dry run, executes nothing
OKTA_CLIENT_SECRET='<from the Okta app>' ./deploy/deploy.sh   # first deploy
./deploy/deploy.sh                                  # every later release (new image)
```

On the first run, `deploy.sh` creates the infrastructure with zero tasks and stores the Okta
client secret (passed on stdin, so it never appears in the process list). It then builds and
pushes a `linux/arm64` image, starts the tasks, publishes the gateway policy and turns on
request logging. It ends by printing the bridge URL and the Okta redirect URI to register. To rotate the Okta secret, rerun with `OKTA_CLIENT_SECRET` set.

The table, KMS key, encryption-key secret and ECR repository are retained if the stack is
deleted. The ALB and table have deletion protection, so turn it off first if you really
intend to tear down.

### 4. Each developer, in Cursor
1. Open `https://<bridge-host>/login` and sign in with Okta. Copy the `bgw_…` token (it's shown once).
2. **Cursor → Settings → Models**
   - **OpenAI API Key → API Key:** paste the token, then turn **Use OpenAI API Key** on.
   - **Override OpenAI Base URL:** on, with Base URL `https://<bridge-host>/v1`.
   - **Anthropic API Key:** leave empty. **AWS Bedrock:** leave off.
   - Add the model names the token page lists (the gateway's aliases for that developer, e.g.
     `bedrock-sonnet`) as custom models and select one.
3. When Okta ends the session, Cursor shows a 401 telling the developer to sign in again.
   When a limit is used up, Cursor shows the gateway's message, which names the limit and
   when it resets.

Check it from a shell: `BRIDGE_TOKEN=bgw_… BASE_URL=https://<bridge-host> ./scripts/smoke_test.sh`

**End-to-end test** with a free Okta org, two test users, limits, logs and teardown:
[docs/e2e-test.md](docs/e2e-test.md).

## Endpoints

| Method and path | Auth | Purpose |
| --- | --- | --- |
| `GET /` , `GET /login`, `GET /callback` | browser | Okta sign-in; shows the bridge token and Cursor instructions |
| `POST /v1/chat/completions` | bridge token | Claude via Messages, others passed through |
| `POST /v1/responses` | bridge token | non-Claude models only, passed through |
| `GET /v1/models` | bridge token | the gateway's listings for this developer (minus `claude-*` names) |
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
  is honored; the default is 16000, clamped to the model's ceiling from the gateway listing.
- **Prompt caching:** `cache_control` on the system prompt (or the last tool when there is no
  system prompt) and on the latest turn's last block. Two of the four allowed breakpoints.
- **Images:** base64 data URLs become image blocks. Remote image URLs become a text placeholder,
  because the bridge doesn't fetch them.
- **Streaming:** text and tool-call deltas are forwarded; thinking blocks aren't exposed.
  `stream_options.include_usage` adds a final usage chunk. A gateway error before the first byte
  (401/403/429…) comes back with its real status code, not inside a 200 stream.
- **Stop reasons:** `refusal` maps to `finish_reason: "content_filter"`.

## Limits and known gaps

- Bedrock Gateway is in preview; verify the policy fields against the current docs before going to production.
- Claude via the Responses API isn't translated; Cursor uses Chat Completions for custom models.
- WAF limits request floods per bridge token before they reach the bridge; the gateway's
  per-developer and per-team limits are the governed ones.
- The `aws:SourceVpce` condition is evaluated by IAM for token callers through the endpoint. Confirm with
  one live request after the first publish: a `403 access_denied` means the condition doesn't
  match (check `BedrockRuntimeEndpointId`).
- `SimulateGatewayPolicy` isn't wrapped by `gateway.py` because its REST path isn't published yet;
  use it from the console to check sample callers (`credentialType: JWT`, `$.jwt.uid`, `$.jwt.team`).

## Layout

| Path | Role |
| --- | --- |
| `app/main.py` | FastAPI app: sign-in routes, routing, gateway calls, header relay, streaming |
| `app/catalog.py` | per-developer model catalog from the gateway's listings (cached 60 s) |
| `app/translate.py` | Chat Completions ⇄ Anthropic Messages (+ `StreamTranslator`) |
| `app/sessions.py` | bridge token → fresh Okta access token (refresh, rotation, revoke) |
| `app/okta.py` | OIDC discovery, authorization code + PKCE, refresh, revoke |
| `app/store.py` | DynamoDB session store, Fernet encryption |
| `app/settings.py` | env config and validation |
| `deploy/bridge.yaml`, `deploy/deploy.sh` | CloudFormation stack and the build/deploy script |
| `deploy/gateway-policy.json`, `deploy/gateway.py` | the gateway policy and the tool that validates, publishes and activates it and sets logging |

## Docs
- [Send requests through a gateway](https://docs.aws.amazon.com/bedrock/latest/userguide/gateway-send-requests.html)
- [Authenticate callers to a gateway](https://docs.aws.amazon.com/bedrock/latest/userguide/gateway-authentication.html)
- [Gateway policy reference](https://docs.aws.amazon.com/bedrock/latest/userguide/gateway-policy-reference.html)
- [How gateway policies work](https://docs.aws.amazon.com/bedrock/latest/userguide/gateway-policies.html)
- [Control model access](https://docs.aws.amazon.com/bedrock/latest/userguide/gateway-model-access.html)
- [Spend and rate limits](https://docs.aws.amazon.com/bedrock/latest/userguide/gateway-spend.html)
- [Request logging](https://docs.aws.amazon.com/bedrock/latest/userguide/gateway-monitoring-logs.html)
