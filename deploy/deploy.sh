#!/usr/bin/env bash
# Build, push and deploy the bridge, then publish the Bedrock Gateway policy and logging.
#
#   ./deploy/deploy.sh plan      # change set + policy dry run; changes nothing
#   ./deploy/deploy.sh                               # first deploy: infra, then asks for the secret
#   OKTA_CLIENT_SECRET=... ./deploy/deploy.sh        # set or rotate the Okta secret inline
#   ./deploy/deploy.sh                               # later deploys (new image, policy)
#
# Needs: AWS CLI v2 with credentials for the target account, Docker (buildx), git, and
# Python 3 with boto3 for deploy/gateway.py (PYTHON=.venv/bin/python, for example).
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
TEMPLATE=deploy/bridge.yaml
ENV_FILE=deploy/bridge.env
MODE="${1:-apply}"

[[ -f $ENV_FILE ]] || { echo "Missing $ENV_FILE (copy deploy/bridge.env.example)"; exit 1; }
set -a
# shellcheck source=/dev/null
source "$ENV_FILE"
set +a
for v in STACK_NAME AWS_REGION VPC_ID PUBLIC_SUBNET_IDS PRIVATE_SUBNET_IDS DOMAIN_NAME \
         HOSTED_ZONE_ID OKTA_ISSUER OKTA_CLIENT_ID; do
  [[ -n "${!v:-}" ]] || { echo "Set $v in $ENV_FILE"; exit 1; }
done
export AWS_REGION AWS_DEFAULT_REGION="$AWS_REGION"
DESIRED_COUNT="${DESIRED_COUNT:-2}"
API_RATE_LIMIT_PER_TOKEN="${API_RATE_LIMIT_PER_TOKEN:-3000}"
PROMPT_CACHE="${PROMPT_CACHE:-5m}"
PYTHON="${PYTHON:-python3}"
gateway() { "$PYTHON" deploy/gateway.py --env-file "$ENV_FILE" "$@"; }

# The stack's roles trust one gateway ARN, so the gateway must exist first. Reuses
# GATEWAY_ID, or a gateway named GATEWAY_NAME (default: the stack name), else creates
# one (it serves nothing until a policy is active) and saves GATEWAY_ID to bridge.env.
if [[ $MODE == plan && -z "${GATEWAY_ID:-}" ]]; then
  GATEWAY_ID=gw_planonly  # plan never creates anything
else
  gateway ensure
  GATEWAY_ID="$(sed -n 's/^GATEWAY_ID=//p' "$ENV_FILE" | tail -1)"
fi

cfn() { aws cloudformation "$@" --region "$AWS_REGION"; }
output() {
  cfn describe-stacks --stack-name "$STACK_NAME" \
    --query "Stacks[0].Outputs[?OutputKey=='$1'].OutputValue" --output text
}
stack_exists() { cfn describe-stacks --stack-name "$STACK_NAME" >/dev/null 2>&1; }
current_image_tag() {
  cfn describe-stacks --stack-name "$STACK_NAME" \
    --query "Stacks[0].Parameters[?ParameterKey=='ImageTag'].ParameterValue" --output text
}

deploy_stack() {  # $1 = image tag, $2 = desired count, then any extra deploy flags
  local tag="$1" count="$2"
  shift 2
  cfn deploy --stack-name "$STACK_NAME" --template-file "$TEMPLATE" \
    --capabilities CAPABILITY_IAM --no-fail-on-empty-changeset \
    --tags app=cursor-bedrock-bridge \
    --parameter-overrides \
      "VpcId=$VPC_ID" "PublicSubnetIds=$PUBLIC_SUBNET_IDS" "PrivateSubnetIds=$PRIVATE_SUBNET_IDS" \
      "DomainName=$DOMAIN_NAME" "HostedZoneId=$HOSTED_ZONE_ID" "GatewayId=$GATEWAY_ID" \
      "OktaIssuer=$OKTA_ISSUER" "OktaClientId=$OKTA_CLIENT_ID" "PromptCache=$PROMPT_CACHE" \
      "ImageTag=$tag" "DesiredCount=$count" "ApiRateLimitPerToken=$API_RATE_LIMIT_PER_TOKEN" \
    "$@"
}

# ------------------------------------------------------------------ plan
if [[ $MODE == plan ]]; then
  tag=bootstrap; count=0
  if stack_exists; then tag="$(current_image_tag)"; count="$DESIRED_COUNT"; fi
  deploy_stack "$tag" "$count" --no-execute-changeset
  cs="$(cfn list-change-sets --stack-name "$STACK_NAME" \
        --query 'sort_by(Summaries,&CreationTime)[-1].ChangeSetId' --output text)"
  cfn describe-change-set --change-set-name "$cs" \
    --query 'Changes[].ResourceChange.[Action,LogicalResourceId,ResourceType,Replacement]' \
    --output table
  echo "Pre-deployment validation findings (empty = none):"
  cfn describe-events --change-set-name "$cs" --output table || true
  echo "Change set $cs was NOT executed. Delete it with:"
  echo "  aws cloudformation delete-change-set --change-set-name $cs --region $AWS_REGION"
  if stack_exists; then
    echo "==> Gateway policy dry run (stores nothing)"
    gateway validate
  fi
  exit 0
fi

# ------------------------------------------------------------------ apply
if ! stack_exists; then
  echo "==> Creating infrastructure (no tasks yet; the image does not exist)"
  deploy_stack bootstrap 0
fi

secret_arn="$(output OktaClientSecretArn)"
if [[ -n "${OKTA_CLIENT_SECRET:-}" ]]; then
  echo "==> Storing the Okta client secret in Secrets Manager"
  # Piped on stdin so the secret never appears in the process list.
  printf '%s' "$OKTA_CLIENT_SECRET" | aws secretsmanager put-secret-value \
    --region "$AWS_REGION" --secret-id "$secret_arn" \
    --secret-string file:///dev/stdin >/dev/null
elif [[ "$(aws secretsmanager get-secret-value --region "$AWS_REGION" --secret-id "$secret_arn" \
          --query SecretString --output text)" == replace-me ]]; then
  echo "The Okta client secret is still the placeholder. Set it, then rerun ./deploy/deploy.sh:"
  echo "  console: Secrets Manager -> $secret_arn -> Retrieve secret value -> Edit (plaintext)"
  echo "  or:      OKTA_CLIENT_SECRET='...' ./deploy/deploy.sh"
  exit 1
fi

repo="$(output RepositoryUri)"
tag="$(git rev-parse --short HEAD 2>/dev/null || echo local)-$(date -u +%Y%m%d%H%M%S)"
echo "==> Building and pushing $repo:$tag (linux/arm64)"
aws ecr get-login-password --region "$AWS_REGION" |
  docker login --username AWS --password-stdin "${repo%%/*}" >/dev/null
docker buildx build --platform linux/arm64 -t "$repo:$tag" --push .

echo "==> Deploying image $tag to $DESIRED_COUNT task(s); waits for the service to be stable"
deploy_stack "$tag" "$DESIRED_COUNT"

echo "==> Publishing the gateway policy (validate, store a version, activate)"
gateway publish
echo "==> Sending gateway request records to $(output GatewayLogsBucketName)"
gateway logging

url="$(output BridgeUrl)"
echo
echo "Bridge:            $url"
echo "Okta redirect URI: $(output OktaRedirectUri)   (register on the Okta app)"
echo "Health:            $(curl -fsS "$url/health" 2>/dev/null || echo 'not reachable yet (DNS/cert propagation)')"
echo "Dashboard:         $(output DashboardName) (CloudWatch)"
echo "Developers sign in at $url/login and set Cursor's base URL to $url/v1"
