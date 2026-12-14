#!/usr/bin/env bash
# Register your Google OAuth client with AgentCore Identity (run once, and
# again if you rotate the client secret).
#
# The client ID and secret are read from hidden prompts and passed straight to
# AgentCore, which stores the secret in Secrets Manager; they never touch the
# CloudFormation template, your shell history or the repo.
#
# Prerequisite (Google Cloud console, your own project):
#   1. Enable the Gmail, Google Calendar and Google Drive APIs.
#   2. OAuth consent screen: External; add yourself as a test user.
#   3. Credentials > Create OAuth client ID > Web application.
# This script prints the redirect URI to add to that client afterwards.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
[[ -f "${REPO_ROOT}/.env" ]] && set -a && source "${REPO_ROOT}/.env" && set +a
AWS_REGION="${AWS_REGION:-us-west-2}"
PROVIDER="${GOOGLE_PROVIDER_NAME:-gp-agent-google}"

read -r -p "Google OAuth client ID: " CLIENT_ID
read -r -s -p "Google OAuth client secret (hidden): " CLIENT_SECRET; echo
[[ "$CLIENT_ID" == *.apps.googleusercontent.com ]] || { echo "That doesn't look like a Google client ID." >&2; exit 1; }
[[ -n "$CLIENT_SECRET" ]] || { echo "Empty secret." >&2; exit 1; }

config="$(CLIENT_ID="$CLIENT_ID" CLIENT_SECRET="$CLIENT_SECRET" python3 -c '
import json, os
print(json.dumps({"googleOauth2ProviderConfig": {"clientId": os.environ["CLIENT_ID"], "clientSecret": os.environ["CLIENT_SECRET"]}}))')"
unset CLIENT_SECRET

# Pass the config on stdin-backed file descriptor, not argv (visible in ps).
if aws bedrock-agentcore-control get-oauth2-credential-provider --name "$PROVIDER" --region "$AWS_REGION" >/dev/null 2>&1; then
  callback="$(aws bedrock-agentcore-control update-oauth2-credential-provider --region "$AWS_REGION" \
    --name "$PROVIDER" --credential-provider-vendor GoogleOauth2 \
    --oauth2-provider-config-input file:///dev/stdin --query callbackUrl --output text <<<"$config")"
  echo "Updated the '${PROVIDER}' credential provider."
else
  callback="$(aws bedrock-agentcore-control create-oauth2-credential-provider --region "$AWS_REGION" \
    --name "$PROVIDER" --credential-provider-vendor GoogleOauth2 \
    --oauth2-provider-config-input file:///dev/stdin --query callbackUrl --output text <<<"$config")"
  echo "Created the '${PROVIDER}' credential provider."
fi
unset config

cat <<MSG

Now, in the Google Cloud console, open your OAuth client and add this under
"Authorized redirect URIs", then save:

  ${callback}

Then ask Andy on Signal something like "what's on my calendar today?".
He'll send a sign-in link the first time.
MSG
