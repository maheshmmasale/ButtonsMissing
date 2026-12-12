#!/usr/bin/env bash
# Deploy / update Space Race Ground Segment on Azure Container Apps inside hack-rg.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

ACTION="${1:-deploy}"
RG="${AZURE_RESOURCE_GROUP:-hack-rg}"
ACR="${ACR_NAME:-}"
ENV_NAME="${ACA_ENV_NAME:-cae-ground-segment}"
APP_NAME="${ACA_APP_NAME:-ground-segment}"
IMAGE_TAG="${IMAGE_TAG:-v1}"
USE_ACR_BUILD="${USE_ACR_BUILD:-0}"

LOC="$(az group show -n "$RG" --query location -o tsv)"
echo "==> Resource Group: $RG ($LOC)"

if [[ "$ACTION" == "status" ]]; then
  FQDN="$(az containerapp show -g "$RG" -n "$APP_NAME" --query "properties.configuration.ingress.fqdn" -o tsv)"
  curl -fsSL "https://$FQDN/status" | jq .
  exit 0
fi

if [[ "$ACTION" == "update-secrets" ]]; then
  echo "==> Updating secrets & env vars on $APP_NAME..."
  az containerapp secret set -g "$RG" -n "$APP_NAME" --secrets \
    spacerace-token="${SPACERACE_API_TOKEN:-placeholder}" \
    anthropic-key="${ANTHROPIC_API_KEY:-placeholder}" \
    durable-key="${DURABLE_API_KEY:-placeholder}" >/dev/null

  ENV_ARGS=(
    "SPACERACE_API_URL=${SPACERACE_API_URL:-}"
    "SPACERACE_API_TOKEN=secretref:spacerace-token"
    "ANTHROPIC_API_KEY=secretref:anthropic-key"
    "DURABLE_API_KEY=secretref:durable-key"
  )
  if [[ -n "${DATABASE_URL:-}" ]]; then
    az containerapp secret set -g "$RG" -n "$APP_NAME" --secrets database-url="$DATABASE_URL" >/dev/null
    ENV_ARGS+=("DATABASE_URL=secretref:database-url")
  fi
  if [[ -n "${INTERNAL_API_KEY:-}" ]]; then
    az containerapp secret set -g "$RG" -n "$APP_NAME" --secrets internal-api-key="$INTERNAL_API_KEY" >/dev/null
    ENV_ARGS+=("INTERNAL_API_KEY=secretref:internal-api-key")
  fi

  az containerapp update -g "$RG" -n "$APP_NAME" --set-env-vars "${ENV_ARGS[@]}" >/dev/null
  FQDN="$(az containerapp show -g "$RG" -n "$APP_NAME" --query "properties.configuration.ingress.fqdn" -o tsv)"
  echo "==> Updated! Live status: https://$FQDN/status"
  exit 0
fi

if [[ -z "$ACR" ]]; then
  echo "ERROR: Set ACR_NAME=<uniquelowercaseacrname> before running deploy or redeploy." >&2
  exit 1
fi

if ! az acr show -g "$RG" -n "$ACR" >/dev/null 2>&1; then
  echo "==> Creating ACR $ACR..."
  az acr create -g "$RG" -n "$ACR" -l "$LOC" --sku Basic --admin-enabled true >/dev/null
else
  az acr update -g "$RG" -n "$ACR" --admin-enabled true >/dev/null
fi

LOGIN_SERVER="$(az acr show -g "$RG" -n "$ACR" --query loginServer -o tsv)"
FULL_IMAGE="$LOGIN_SERVER/$APP_NAME:$IMAGE_TAG"

pushd "$PROJECT_ROOT/.." >/dev/null   # repo root: image also needs astrokit/
if [[ "$USE_ACR_BUILD" == "1" ]]; then
  echo "==> Building image via ACR Tasks ($FULL_IMAGE)..."
  az acr build -r "$ACR" -t "$APP_NAME:$IMAGE_TAG" -f ground-segment/Dockerfile .
else
  echo "==> Building linux/amd64 image locally via Docker ($FULL_IMAGE)..."
  docker build --platform linux/amd64 -f ground-segment/Dockerfile --tag "$FULL_IMAGE" .
  az acr login --name "$ACR"
  docker push "$FULL_IMAGE"
fi
popd >/dev/null

if [[ "$ACTION" == "redeploy" ]]; then
  echo "==> Updating Container App $APP_NAME -> $FULL_IMAGE..."
  az containerapp update -g "$RG" -n "$APP_NAME" --image "$FULL_IMAGE" >/dev/null
  FQDN="$(az containerapp show -g "$RG" -n "$APP_NAME" --query "properties.configuration.ingress.fqdn" -o tsv)"
  echo "==> Redeployed! Live status: https://$FQDN/status"
  exit 0
fi

if ! az containerapp env show -g "$RG" -n "$ENV_NAME" >/dev/null 2>&1; then
  echo "==> Creating Container Apps Environment $ENV_NAME..."
  az containerapp env create -g "$RG" -n "$ENV_NAME" -l "$LOC" >/dev/null
fi

ACR_PASS="$(az acr credential show -g "$RG" -n "$ACR" --query "passwords[0].value" -o tsv)"

SECRETS=(
  "spacerace-token=${SPACERACE_API_TOKEN:-placeholder}"
  "anthropic-key=${ANTHROPIC_API_KEY:-placeholder}"
  "durable-key=${DURABLE_API_KEY:-placeholder}"
  "database-url=${DATABASE_URL:-placeholder}"
)
ENV_VARS=(
  "SPACERACE_API_URL=${SPACERACE_API_URL:-}"
  "SPACERACE_API_TOKEN=secretref:spacerace-token"
  "ANTHROPIC_API_KEY=secretref:anthropic-key"
  "DURABLE_API_KEY=secretref:durable-key"
)
if [[ -n "${DATABASE_URL:-}" ]]; then
  ENV_VARS+=("DATABASE_URL=secretref:database-url")
fi
if [[ -n "${INTERNAL_API_KEY:-}" ]]; then
  SECRETS+=("internal-api-key=$INTERNAL_API_KEY")
  ENV_VARS+=("INTERNAL_API_KEY=secretref:internal-api-key")
fi

echo "==> Deploying Container App $APP_NAME (--min-replicas 1 --max-replicas 1)..."
az containerapp create -g "$RG" -n "$APP_NAME" --environment "$ENV_NAME" \
  --image "$FULL_IMAGE" \
  --registry-server "$LOGIN_SERVER" \
  --registry-username "$ACR" \
  --registry-password "$ACR_PASS" \
  --min-replicas 1 --max-replicas 1 \
  --cpu 1.0 --memory 2.0Gi \
  --ingress external --target-port 8080 \
  --secrets "${SECRETS[@]}" \
  --env-vars "${ENV_VARS[@]}" >/dev/null

FQDN="$(az containerapp show -g "$RG" -n "$APP_NAME" --query "properties.configuration.ingress.fqdn" -o tsv)"
echo "==> Deployed! Status URL: https://$FQDN/status"
