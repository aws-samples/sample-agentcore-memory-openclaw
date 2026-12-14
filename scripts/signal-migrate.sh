#!/usr/bin/env bash
#
# signal-migrate.sh: move a registered Signal account (signal-cli config) from
# this machine into the relay's encrypted EFS volume.
#
#   1. Checks the config folder holds an account (data/accounts.json).
#   2. Stops the local signal-cli container: an account must never run in two
#      places at once (it corrupts the encryption sessions).
#   3. Uploads the folder as a tarball to the private artifact bucket,
#      encrypted with the stack's KMS key. The relay's seed step copies it into
#      EFS on its next start and deletes the upload (a 1-day lifecycle rule
#      removes it regardless).
#   4. Restarts the relay service if the stack already exists.
#
# Nothing is printed from the config folder.
#
# Usage: scripts/signal-migrate.sh [config-dir]   (default ~/signal-bot/config)
set -euo pipefail

CONFIG_DIR="${1:-$HOME/signal-bot/config}"
AWS_REGION="${AWS_REGION:-us-west-2}"
STACK_NAME="${STACK_NAME:-gp-agent}"
LOCAL_CONTAINER="${LOCAL_CONTAINER:-signal-api}"

[[ -f "${CONFIG_DIR}/data/accounts.json" ]] || { echo "No Signal account in ${CONFIG_DIR} (data/accounts.json missing)." >&2; exit 1; }
ACCOUNT_ID="$(aws sts get-caller-identity --query Account --output text)"
BUCKET="${ARTIFACT_BUCKET:-${STACK_NAME}-cfn-${ACCOUNT_ID}-${AWS_REGION}}"
KEY="signal-seed/${STACK_NAME}/config.tar.gz"

if docker ps --format '{{.Names}}' 2>/dev/null | grep -qx "$LOCAL_CONTAINER"; then
  echo "Stopping the local '${LOCAL_CONTAINER}' container (one copy of the account at a time)..."
  docker stop "$LOCAL_CONTAINER" >/dev/null
  docker update --restart=no "$LOCAL_CONTAINER" >/dev/null 2>&1 || true
fi

umask 077
archive="$(mktemp -t signal-seed).tar.gz"
trap 'rm -f "$archive"' EXIT
# COPYFILE_DISABLE: no macOS "._*" metadata files in the archive.
COPYFILE_DISABLE=1 tar -czf "$archive" -C "$CONFIG_DIR" data
aws s3 cp "$archive" "s3://${BUCKET}/${KEY}" --region "$AWS_REGION" --only-show-errors \
  --sse aws:kms --sse-kms-key-id "alias/${STACK_NAME}-encryption-key"
echo "Uploaded the Signal config (encrypted) for the relay to pick up."

CLUSTER="${STACK_NAME}-relay"
if aws ecs describe-services --cluster "$CLUSTER" --services "${STACK_NAME}-relay" --region "$AWS_REGION" \
     --query 'services[?status==`ACTIVE`].serviceName' --output text 2>/dev/null | grep -q .; then
  aws ecs update-service --cluster "$CLUSTER" --service "${STACK_NAME}-relay" --force-new-deployment \
    --region "$AWS_REGION" >/dev/null
  echo "Restarting the relay so it seeds from the upload."
else
  echo "The relay isn't deployed yet; run scripts/deploy.sh next."
fi
echo
echo "Keep ${CONFIG_DIR} as an offline backup only. Never run it locally again while the relay runs."
