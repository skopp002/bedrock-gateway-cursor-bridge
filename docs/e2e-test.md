# End-to-end test with a free Okta org

This runs the real path: Okta sign-in, then Cursor → bridge (ECS) → Bedrock Gateway → Claude,
with per-developer limits and logs. Allow about two hours the first time.

Cursor calls custom base URLs from Cursor's servers, so the bridge has to be deployed at a
public HTTPS URL. A laptop-only test can't include Cursor.

## 0. Before you start

| Need | Notes |
| --- | --- |
| AWS account with **Bedrock Gateway preview access** in `us-east-1` | `CUSTOM_JWT` only works in Regions with AgentCore Identity |
| Bedrock model access | Claude Sonnet 5.5 and Haiku 5.5 (and `openai.gpt-5.4` if you keep `bedrock-gpt`) as `us.` inference profiles. Already ACTIVE in the test account: `us.anthropic.claude-sonnet-5-5`, `us.anthropic.claude-haiku-5-5`, `us.openai.gpt-5.4` |
| VPC | 2 public + 2 private subnets, NAT gateway, DNS hostnames and DNS support on, no existing `bedrock-runtime` endpoint with private DNS |
| Route 53 public hosted zone | e.g. `test.example.com`; the bridge becomes `cursor-bridge.test.example.com` |
| Laptop | AWS CLI v2, Docker with `buildx`, Python 3 with `boto3` (the repo's `.venv` works), `curl` |
| Two Okta test users | `alice` (engineering) and `bob` (contractor), to show per-user and per-team behaviour |

**Cost while it runs:** roughly $3–5 a day. The main costs are the ALB, the NAT gateway (if you
create one), the interface endpoint, WAF and Fargate. Set `DESIRED_COUNT=1` for the test.
Model calls are billed as usual, and the gateway limits cap them.

## 1. Okta (free Integrator plan)

1. Sign up at **developer.okta.com** (Integrator Free Plan). Your org is
   `https://<org>.okta.com`, or `https://integrator-<n>.okta.com`.
2. **Directory → People:** create `alice` and `bob`. Set a password and turn on *User must
   change password* off. On each profile set **Department**: alice = `engineering`,
   bob = `contractor`.
3. **Security → API → Authorization Servers → `default`.** The free plan's `default` server is a
   custom authorization server, which is what the gateway needs.
   - Note the **Issuer** (`https://<org>.okta.com/oauth2/default`) and the **Audience**
     (`api://default`). Use that audience as `OKTA_AUDIENCE` below.
   - **Scopes → Add Scope:** `bedrock.invoke`.
   - **Claims → Add Claim:** name `team`, include in **Access Token**, **Always**, value type
     Expression, value `user.department != null ? user.department : "unassigned"`.
     The gateway refuses a token without `team` (`403 gateway_identity_claim_missing`).
   - **Access Policies:** add a policy for the bridge app (step 4) with a rule:
     grant types *Authorization Code* + *Refresh Token*, scopes `openid`, `offline_access`,
     `bedrock.invoke`, **access token lifetime 5 minutes** (so refresh and revocation show up
     quickly), refresh token lifetime e.g. 1 day.
4. **Applications → Create App Integration → OIDC → Web Application**
   - Grant types: Authorization Code, **Refresh Token**
   - Sign-in redirect URI: `https://cursor-bridge.test.example.com/callback`
   - Refresh token behaviour: **Rotate token after every use**, grace period 30 s
   - Assignments: alice and bob
   - Copy the **Client ID** and **Client secret**.
5. Check the claims before anything else. In **Authorization Servers → default → Token
   Preview**, choose the app, grant type Authorization Code, user alice and scopes
   `openid offline_access bedrock.invoke`. The access token must contain `uid` (00u…),
   `cid` (the client ID), `aud` = `api://default`, `scp` including `bedrock.invoke` and
   `team: "engineering"`.

## 2. Bedrock Gateway

1. Nothing to do by hand. `deploy.sh` runs `deploy/gateway.py ensure`. That reuses `GATEWAY_ID`
   or a gateway named `GATEWAY_NAME`, or creates one (it serves nothing until a policy is
   active), and saves the ID to `bridge.env`.
2. Check the alias model IDs in `deploy/gateway-policy.json` against your account's model
   access (`aws bedrock list-inference-profiles`). The aliases use the current models,
   `anthropic.claude-sonnet-5-5` and `anthropic.claude-haiku-5-5`. Remove `bedrock-gpt` if you don't have the GPT model; a model the gateway can't
   serve fails validation (warnings fail by default).

## 3. Deploy

```bash
cp deploy/bridge.env.example deploy/bridge.env
```

Fill in `deploy/bridge.env`:

```
STACK_NAME=cursor-bridge-e2e
AWS_REGION=us-east-1
VPC_ID=…  PUBLIC_SUBNET_IDS=…,…  PRIVATE_SUBNET_IDS=…,…
DOMAIN_NAME=cursor-bridge.test.example.com
HOSTED_ZONE_ID=Z…
GATEWAY_ID=gw_…
OKTA_ISSUER=https://<org>.okta.com/oauth2/default
OKTA_CLIENT_ID=0oa…
OKTA_AUDIENCE=api://default
DESIRED_COUNT=1
```

```bash
export PYTHON=.venv/bin/python
./deploy/deploy.sh plan                                  # review the change set; changes nothing
OKTA_CLIENT_SECRET='<client secret>' ./deploy/deploy.sh  # ~15 min: stack, image, policy, logging
```

The run ends by printing the bridge URL and the gateway policy version it activated. If
`publish` fails validation, it prints each error and warning with its JSON path. Fix the
policy and rerun `./deploy/deploy.sh`.

Then check: `curl https://cursor-bridge.test.example.com/health` → `{"status":"ok",…}`.

## 4. Test matrix

Run each step and compare with the expected result. Bridge logs are in the stack's log group
(`LogGroupName` output); each gateway call logs one
`gateway uid=… model=… status=… request_id=… limit=… remaining=…` line.

### A. Sign-in and per-developer catalog
1. Browser (private window) → `/login` → sign in as **alice**.
   **Expect:** the token page shows a `bgw_…` token and the models `bedrock-sonnet`,
   `bedrock-haiku` and `bedrock-gpt`.
2. Another private window → sign in as **bob**.
   **Expect:** only `bedrock-haiku` (the `contractors-haiku-only` filter).
3. `BRIDGE_TOKEN=<alice's token> BASE_URL=https://cursor-bridge.test.example.com MODEL=bedrock-sonnet ./scripts/smoke_test.sh`
   **Expect:** whoami shows alice's `uid`, the models list matches step 1, the plain chat
   answers `pong`, and the stream ends with a usage chunk and `[DONE]`.

### B. Per-team model access
4. With bob's token, call `bedrock-sonnet`:
   ```bash
   curl -sS -i https://cursor-bridge.test.example.com/v1/chat/completions \
     -H "Authorization: Bearer $BOB" -H 'Content-Type: application/json' \
     -d '{"model":"bedrock-sonnet","messages":[{"role":"user","content":"hi"}]}'
   ```
   **Expect:** `400` with code `gateway_unroutable_request`. The same call with
   `bedrock-haiku` succeeds.

### C. Cursor
5. In Cursor, sign in as alice: **Settings → Models**
   - OpenAI API Key = alice's token, *Use OpenAI API Key* on
   - Override OpenAI Base URL on: `https://cursor-bridge.test.example.com/v1`
   - Anthropic API Key empty, AWS Bedrock off
   - Add custom model `bedrock-sonnet` and select it
6. Chat: ask a question. **Expect:** a streamed answer.
7. Agent mode: ask it to create and edit a file. **Expect:** tool calls run and the edits
   apply. This exercises tool-call translation and parallel tool results.
8. Ask a follow-up in the same agent chat, then check the logs (step 11).
   **Expect:** `cache_read` tokens above zero on later turns (prompt caching).

### D. Limits reach Cursor
9. Publish a temporary policy with a tiny request limit for alice. The new limit has its own
   `id`, so removing it later drops its balance and doesn't touch the real ones:
   ```bash
   .venv/bin/python - <<'EOF'
   import json
   p = json.load(open("deploy/gateway-policy.json"))
   p["models"]["limits"].append({"id": "e2e-burst", "group_by": ["identity.caller_id"],
       "entries": [{"rate": [{"amount": "3", "unit": "requests", "period": "minute"}]}]})
   json.dump(p, open("/tmp/gateway-policy.e2e.json", "w"), indent=2)
   EOF
   .venv/bin/python deploy/gateway.py --policy /tmp/gateway-policy.e2e.json publish
   ```
   Wait 60 s (activation propagation), then send 5 quick requests with alice's token:
   ```bash
   for i in 1 2 3 4 5; do curl -sS -o /dev/null -w '%{http_code} ' \
     https://cursor-bridge.test.example.com/v1/chat/completions \
     -H "Authorization: Bearer $ALICE" -H 'Content-Type: application/json' \
     -d '{"model":"bedrock-haiku","messages":[{"role":"user","content":"hi"}],"max_tokens":8}'; done; echo
   ```
   **Expect:** `200 200 200 429 429`. Repeat one call with `-i`: the 429 carries
   `x-amzn-gateway-refusal: gateway_spending_limit_exceeded`, `retry-after`, and a message
   naming `e2e-burst`. Bob's requests still succeed, because the limit is per developer.
   In Cursor, alice sees the gateway's message.
10. Restore the real policy: `.venv/bin/python deploy/gateway.py publish`.

### E. Attribution
11. About 5 minutes after the first request, open the `GatewayLogsBucketName` bucket under
    `gateway-logs/gateway/<gw id>/year=…/`. Download an object and run
    `zstd -dc <file>.json.zst | python3 -m json.tool | less`.
    **Expect:** records with `bedrock.identity.caller_id` = alice's or bob's Okta `uid`,
    `bedrock.identity.team`, `gen_ai.request.model` = the alias, `bedrock.model.served`,
    token counts and `bedrock.request.cost`. They contain no prompt text.
12. CloudTrail → Event history doesn't show data events. Look in the trail's S3 bucket
    (`AWSLogs/<account>/CloudTrail/us-east-1/…`).
    **Expect:** `Messages` / `ListGatewayModels` events with
    `additionalEventData.jwt.claims.sub` = the user's login.
13. CloudWatch → Dashboards → the `DashboardName` output.
    **Expect:** requests by model, the 429s under refusals, and `e2e-burst` under limit refusals.

### F. Okta stays in control
14. Okta → Directory → People → **bob → Deactivate**. Within 5 minutes (the access-token
    lifetime), bob's next request returns **401** "Your Okta session has ended… sign in at
    …/login". Alice is unaffected.
15. `curl -X POST …/v1/session/revoke -H "Authorization: Bearer $ALICE"` → `204`. The token
    then gets 401, and Okta shows the refresh token revoked.

### G. Private-only gateway (negative test)
16. Right after the first publish, the bridge's own requests (steps 3 and 6) prove the
    `aws:SourceVpce` condition admits the bridge. If step 3 returns `403 access_denied`, the
    condition isn't matching. Check that the `BedrockRuntimeEndpointId` output is in the
    rendered policy (`deploy/gateway.py render`) and that the tasks resolve `bedrock-runtime` to
    private IPs (private DNS on the endpoint).

## 5. Tear down

```bash
aws cloudformation update-termination-protection --no-enable-termination-protection \
  --stack-name cursor-bridge-e2e 2>/dev/null || true
```

Then turn off ALB deletion protection: EC2 → Load balancers → Attributes. Turn off table
deletion protection: DynamoDB → table → Additional settings. Then:

```bash
aws cloudformation delete-stack --stack-name cursor-bridge-e2e --region us-east-1
```

These are retained on purpose; delete them by hand:
- the DynamoDB table
- the KMS key (schedule deletion)
- the encryption-key secret
- the ECR repository
- both S3 buckets (empty them first)

Also delete the gateway in the Bedrock console and the Okta app.

## If something fails

| Symptom | Likely cause |
| --- | --- |
| Okta error page after sign-in, `invalid_scope` | `bedrock.invoke` scope missing, or the access policy rule doesn't allow it or Refresh Token |
| Sign-in works but no refresh token ("offline_access") | Refresh Token grant not enabled on the app or in the access policy rule |
| `403 gateway_identity_claim_missing` | the access token has no `team` claim (step 1.3) |
| `401` from the gateway on every call | `OKTA_AUDIENCE` doesn't equal the token's `aud`, or `cid` doesn't match `OKTA_CLIENT_ID` |
| Token page lists no models | the policy isn't active yet (wait 60 s), or the listing was refused; look for `gateway model list status=` in the bridge logs |
| `400 gateway_model_not_served` | the alias model isn't available as a `us.` profile in your account |
| Cursor says the model isn't found | the name doesn't match the token page exactly; never use a `claude-*` name |
| Stack stuck on the ECS service | tasks can't start; check the service events and the log group (often the image or a secret) |
