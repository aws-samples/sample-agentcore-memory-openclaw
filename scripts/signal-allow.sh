#!/usr/bin/env bash
#
# signal-allow.sh: allow a Signal sender to talk to Andy.
#
# Prompts for the phone number (E.164, e.g. +15551234567) or Signal account
# UUID without echoing it, then stores the allowlist as an SSM SecureString
# encrypted with the stack's KMS key. The relay re-reads it within a minute.
#
# Usage: scripts/signal-allow.sh [user-id]       (default: owner)
#        scripts/signal-allow.sh --remove
set -euo pipefail

AWS_REGION="${AWS_REGION:-us-west-2}"
STACK_NAME="${STACK_NAME:-gp-agent}"
PARAM="/${STACK_NAME}/signal/allowlist"
MODE="add"; USER_ID="owner"
if [[ "${1:-}" == "--remove" ]]; then MODE="remove"; elif [[ -n "${1:-}" ]]; then USER_ID="$1"; fi
[[ "$USER_ID" =~ ^[A-Za-z0-9_-]{1,64}$ ]] || { echo "Invalid user id." >&2; exit 1; }

read -r -s -p "Signal phone number (+15551234567) or account UUID: " SENDER; echo
SENDER="${SENDER//[[:space:]]/}"
if [[ ! "$SENDER" =~ ^\+[1-9][0-9]{6,14}$ && ! "$SENDER" =~ ^[0-9a-fA-F-]{36}$ ]]; then
  echo "That doesn't look like +<country><number> or a UUID." >&2; exit 1
fi

current="$(aws ssm get-parameter --name "$PARAM" --with-decryption --region "$AWS_REGION" \
  --query Parameter.Value --output text 2>/dev/null || echo '{}')"
updated="$(SENDER="$SENDER" USER_ID="$USER_ID" MODE="$MODE" CURRENT="$current" python3 -c '
import json, os
data = json.loads(os.environ["CURRENT"] or "{}")
sender = os.environ["SENDER"]
sender = sender.lower() if not sender.startswith("+") else sender
if os.environ["MODE"] == "remove":
    data.pop(sender, None)
else:
    data[sender] = os.environ["USER_ID"]
print(json.dumps(data))
')"
aws ssm put-parameter --name "$PARAM" --type SecureString --overwrite \
  --key-id "alias/${STACK_NAME}-encryption-key" --value "$updated" --region "$AWS_REGION" >/dev/null
count="$(python3 -c 'import json,sys; print(len(json.loads(sys.argv[1])))' "$updated")"
echo "Saved. The allowlist has ${count} sender(s); the relay picks it up within a minute."
