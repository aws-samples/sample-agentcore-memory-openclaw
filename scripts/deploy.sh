#!/usr/bin/env bash
#
# deploy.sh: build and deploy the gp-agent stack.
#
# Stages:
#   1. Prerequisites   aws, docker (+ buildx), python3, zip; resolve the account
#   2. Validate        upload the template to a private S3 bucket and validate
#                      (it is over the 51,200-byte inline limit)
#   3. ECR repository  create if missing (<STACK_NAME>-agent, scan on push)
#   4. Build & push    linux/arm64 agent image, tagged with DEPLOYMENT_VERSION
#   5. Lambda code     zip lambdas/cron/ to S3, keyed by a hash of its sources
#   6. Stack           create or update the CloudFormation stack (waits); the
#                      template points the Lambda at that S3 object
#
# Configuration comes from the environment, then from .env at the repo root
# (environment wins). See .env.example.
#
# Usage:
#   cp .env.example .env && $EDITOR .env && scripts/deploy.sh
#   STACK_NAME=andy-dev scripts/deploy.sh
set -euo pipefail

log() { printf '%s\n' "$*" >&2; }

fail() {
  local stage="$1"; shift || true
  [[ "$#" -gt 0 ]] && log "ERROR: $*"
  log "DEPLOY FAILED at stage: ${stage}"
  exit 1
}

# Load KEY=VALUE pairs from a .env file without overriding variables that are
# already set. Ignores blank lines, comments and a leading `export `; strips
# surrounding quotes.
load_dotenv() {
  local env_file="$1" line key value
  [[ -f "$env_file" ]] || return 0
  log "Loading configuration from ${env_file}"
  while IFS= read -r line || [[ -n "$line" ]]; do
    line="${line%$'\r'}"
    [[ -z "$line" || "$line" =~ ^[[:space:]]*# ]] && continue
    line="${line#"${line%%[![:space:]]*}"}"
    line="${line#export }"
    [[ "$line" == *"="* ]] || continue
    key="${line%%=*}"; key="${key//[[:space:]]/}"
    value="${line#*=}"
    [[ -z "$key" ]] && continue
    if [[ "$value" == \"*\" || "$value" == \'*\' ]]; then
      value="${value:1:${#value}-2}"
    fi
    [[ -z "${!key:-}" ]] && export "$key=$value"
  done < "$env_file"
}

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
load_dotenv "${REPO_ROOT}/.env"

AWS_REGION="${AWS_REGION:-us-west-2}"
STACK_NAME="${STACK_NAME:-gp-agent}"
TEMPLATE_FILE="${REPO_ROOT}/template.yaml"
DOCKERFILE="${REPO_ROOT}/agent-container/Dockerfile"
CRON_SRC_DIR="${REPO_ROOT}/lambdas/cron"

# Unique per deploy: AgentCore only rolls a new container when the image URI
# changes, so the tag must change every time.
DEPLOYMENT_VERSION="${DEPLOYMENT_VERSION:-$(date +%s)}"
ECR_REPO_NAME="${STACK_NAME}-agent"
PLATFORM="linux/arm64"

MODEL_ID="${MODEL_ID:-us.anthropic.claude-haiku-4-5-20251001-v1:0}"
# AgentCore Memory overrides accept Amazon Nova models (not Anthropic/Meta).
MEMORY_MODEL_ID="${MEMORY_MODEL_ID:-us.amazon.nova-2-lite-v1:0}"
USER_TIMEZONE="${USER_TIMEZONE:-America/Los_Angeles}"
MEMORY_RECORD_EXPIRY_DAYS="${MEMORY_RECORD_EXPIRY_DAYS:-365}"
EVENT_EXPIRY_DAYS="${EVENT_EXPIRY_DAYS:-30}"
MONTHLY_BUDGET_LIMIT="${MONTHLY_BUDGET_LIMIT:-25}"
ALERT_EMAIL="${ALERT_EMAIL:-}"
LOG_RETENTION_DAYS="${LOG_RETENTION_DAYS:-30}"

stage_prerequisites() {
  log "==> [1/6] Prerequisites"
  local tool
  for tool in aws docker python3 zip; do
    command -v "$tool" >/dev/null 2>&1 || fail "Prerequisites" "'${tool}' not found on PATH."
  done
  docker buildx version >/dev/null 2>&1 || fail "Prerequisites" "'docker buildx' is not available."
  docker info >/dev/null 2>&1 || fail "Prerequisites" "Docker is not running."
  [[ -f "$TEMPLATE_FILE" ]] || fail "Prerequisites" "template not found at ${TEMPLATE_FILE}."

  if [[ -z "${AWS_ACCOUNT_ID:-}" ]]; then
    AWS_ACCOUNT_ID="$(aws sts get-caller-identity --query Account --output text 2>&1)" \
      || fail "Prerequisites" "AWS CLI is not authenticated (try: aws sso login): ${AWS_ACCOUNT_ID}"
  fi
  REGISTRY="${AWS_ACCOUNT_ID}.dkr.ecr.${AWS_REGION}.amazonaws.com"
  ARTIFACT_BUCKET="${ARTIFACT_BUCKET:-${STACK_NAME}-cfn-${AWS_ACCOUNT_ID}-${AWS_REGION}}"
  IMAGE_URI="${REGISTRY}/${ECR_REPO_NAME}:${DEPLOYMENT_VERSION}"
  log "Region ${AWS_REGION} | Stack ${STACK_NAME} | Image ${IMAGE_URI}"
}

# Private bucket for CloudFormation templates and Lambda code (no public
# access, TLS only). Templates expire after 30 days; Lambda code is kept so a
# rollback can always find the previous version.
ensure_artifact_bucket() {
  if ! aws s3api head-bucket --bucket "$ARTIFACT_BUCKET" >/dev/null 2>&1; then
    log "Creating artifact bucket ${ARTIFACT_BUCKET}"
    local location=()
    [[ "$AWS_REGION" != "us-east-1" ]] && location=(--create-bucket-configuration "LocationConstraint=${AWS_REGION}")
    aws s3api create-bucket --bucket "$ARTIFACT_BUCKET" --region "$AWS_REGION" "${location[@]}" >/dev/null \
      || fail "Template validation" "could not create ${ARTIFACT_BUCKET}."
  fi
  aws s3api put-public-access-block --bucket "$ARTIFACT_BUCKET" \
       --public-access-block-configuration BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true \
    && aws s3api put-bucket-policy --bucket "$ARTIFACT_BUCKET" --policy "{\"Version\":\"2012-10-17\",\"Statement\":[{\"Sid\":\"TLSOnly\",\"Effect\":\"Deny\",\"Principal\":\"*\",\"Action\":\"s3:*\",\"Resource\":[\"arn:aws:s3:::${ARTIFACT_BUCKET}\",\"arn:aws:s3:::${ARTIFACT_BUCKET}/*\"],\"Condition\":{\"Bool\":{\"aws:SecureTransport\":\"false\"}}}]}" \
    && aws s3api put-bucket-lifecycle-configuration --bucket "$ARTIFACT_BUCKET" \
         --lifecycle-configuration '{"Rules":[{"ID":"expire-templates","Status":"Enabled","Filter":{"Prefix":"templates/"},"Expiration":{"Days":30}}]}' \
    || fail "Template validation" "could not configure ${ARTIFACT_BUCKET}."
}

stage_validate_template() {
  log "==> [2/6] Validating template"
  ensure_artifact_bucket
  local key="templates/${DEPLOYMENT_VERSION}/template.yaml"
  aws s3 cp "$TEMPLATE_FILE" "s3://${ARTIFACT_BUCKET}/${key}" --region "$AWS_REGION" --only-show-errors \
    || fail "Template validation" "upload failed."
  aws cloudformation validate-template \
    --template-url "https://${ARTIFACT_BUCKET}.s3.${AWS_REGION}.amazonaws.com/${key}" \
    --region "$AWS_REGION" >/dev/null || fail "Template validation"
}

stage_ecr_repository() {
  log "==> [3/6] ECR repository ${ECR_REPO_NAME}"
  if ! aws ecr describe-repositories --repository-names "$ECR_REPO_NAME" \
        --region "$AWS_REGION" >/dev/null 2>&1; then
    aws ecr create-repository --repository-name "$ECR_REPO_NAME" \
      --image-scanning-configuration scanOnPush=true \
      --image-tag-mutability IMMUTABLE \
      --encryption-configuration encryptionType=KMS \
      --region "$AWS_REGION" >/dev/null || fail "ECR repository"
    log "Created ${ECR_REPO_NAME}."
  fi
  # Every deploy pushes a new immutable tag; keep only the newest images.
  aws ecr put-lifecycle-policy --repository-name "$ECR_REPO_NAME" --region "$AWS_REGION" \
    --lifecycle-policy-text '{"rules":[{"rulePriority":1,"description":"Keep the 5 newest images","selection":{"tagStatus":"any","countType":"imageCountMoreThan","countNumber":5},"action":{"type":"expire"}}]}' \
    >/dev/null || fail "ECR repository" "could not set the lifecycle policy."
}

stage_build_and_push() {
  log "==> [4/6] Building and pushing ${PLATFORM} image"
  aws ecr get-login-password --region "$AWS_REGION" \
    | docker login --username AWS --password-stdin "$REGISTRY" >&2 \
    || fail "Build and push" "ECR login failed."
  docker buildx build --platform "$PLATFORM" --file "$DOCKERFILE" \
    --tag "$IMAGE_URI" --provenance=false --push "$REPO_ROOT" >&2 \
    || fail "Build and push"
}

stage_package_lambda() {
  log "==> [5/6] Packaging the reminder Lambda"
  # Key by a hash of the sources: unchanged code keeps the same key, so
  # CloudFormation leaves the function alone; changed code gets a new key.
  local hash
  hash="$(cat "${CRON_SRC_DIR}/handler.py" "${CRON_SRC_DIR}/requirements.txt" | shasum -a 256 | cut -c1-16)"
  CRON_CODE_KEY="lambda/cron/${hash}.zip"
  if aws s3api head-object --bucket "$ARTIFACT_BUCKET" --key "$CRON_CODE_KEY" >/dev/null 2>&1; then
    log "Unchanged (${CRON_CODE_KEY})."
    return 0
  fi

  local build_dir zip_file
  build_dir="$(mktemp -d)"
  zip_file="$(mktemp -u).zip"
  # The Lambda runtime's bundled boto3 may predate the bedrock-agentcore
  # service model, so package a current one (pure Python, any platform).
  if python3 -m pip install --quiet --target "$build_dir" -r "${CRON_SRC_DIR}/requirements.txt" >&2 \
      && cp "${CRON_SRC_DIR}/handler.py" "$build_dir/" \
      && ( cd "$build_dir" && zip -qr "$zip_file" . -x '*.pyc' -x '*/__pycache__/*' ) \
      && aws s3 cp "$zip_file" "s3://${ARTIFACT_BUCKET}/${CRON_CODE_KEY}" --region "$AWS_REGION" --only-show-errors; then
    rm -rf "$build_dir" "$zip_file"
    log "Uploaded ${CRON_CODE_KEY}."
  else
    rm -rf "$build_dir" "$zip_file"
    fail "Lambda packaging"
  fi
}

stage_deploy_stack() {
  log "==> [6/6] Deploying stack ${STACK_NAME} (this waits for completion)"
  # A first create that failed leaves ROLLBACK_COMPLETE, which can't be
  # updated. It has no live resources (only Retain ones survive), so delete it.
  local status
  status="$(aws cloudformation describe-stacks --stack-name "$STACK_NAME" --region "$AWS_REGION" \
    --query 'Stacks[0].StackStatus' --output text 2>/dev/null || true)"
  if [[ "$status" == "ROLLBACK_COMPLETE" ]]; then
    log "Removing failed first create (ROLLBACK_COMPLETE)..."
    aws cloudformation delete-stack --stack-name "$STACK_NAME" --region "$AWS_REGION"
    aws cloudformation wait stack-delete-complete --stack-name "$STACK_NAME" --region "$AWS_REGION" \
      || fail "Stack deploy" "could not delete the failed stack."
  fi
  aws cloudformation deploy \
    --stack-name "$STACK_NAME" \
    --template-file "$TEMPLATE_FILE" \
    --s3-bucket "$ARTIFACT_BUCKET" \
    --s3-prefix "templates/${DEPLOYMENT_VERSION}" \
    --region "$AWS_REGION" \
    --capabilities CAPABILITY_NAMED_IAM \
    --no-fail-on-empty-changeset \
    --parameter-overrides \
      "ModelId=${MODEL_ID}" \
      "MemoryModelId=${MEMORY_MODEL_ID}" \
      "UserTimezone=${USER_TIMEZONE}" \
      "MemoryRecordExpiryDays=${MEMORY_RECORD_EXPIRY_DAYS}" \
      "EventExpiryDays=${EVENT_EXPIRY_DAYS}" \
      "MonthlyBudgetLimit=${MONTHLY_BUDGET_LIMIT}" \
      "AlertEmail=${ALERT_EMAIL}" \
      "LogRetentionDays=${LOG_RETENTION_DAYS}" \
      "DeploymentVersion=${DEPLOYMENT_VERSION}" \
      "ContainerImageUri=${IMAGE_URI}" \
      "CronCodeS3Bucket=${ARTIFACT_BUCKET}" \
      "CronCodeS3Key=${CRON_CODE_KEY}" >&2 \
    || fail "Stack deploy" "see the CloudFormation console events for ${STACK_NAME}."
}

main() {
  log "Deploying '${STACK_NAME}' to ${AWS_REGION}."
  stage_prerequisites
  stage_validate_template
  stage_ecr_repository
  stage_build_and_push
  stage_package_lambda
  stage_deploy_stack
  log "Done. Stack outputs:"
  aws cloudformation describe-stacks --stack-name "$STACK_NAME" --region "$AWS_REGION" \
    --query 'Stacks[0].Outputs[].[OutputKey,OutputValue]' --output table >&2
}

main "$@"
