# Security

This is a personal, single-user project. Report a vulnerability privately
through GitHub's "Report a vulnerability" (security advisory) on this
repository, not in a public issue.

## Current controls

- **Encryption at rest:** AgentCore Memory, the user-settings table, the
  outbound queue and the alert topic use one customer-managed KMS key with
  rotation enabled.
- **Training:** chat and memory extraction run on Bedrock models in your
  account (memory strategies use "built-in with overrides").
- **Least privilege:** separate IAM roles for the runtime, memory, cron Lambda
  and scheduler, scoped to stack-named resources. The runtime may only manage
  schedules in its own group and pass only the scheduler role.
- **Input validation:** `user_id` must match `^[A-Za-z0-9_-]{1,64}$`. The
  persona-mode switch is decided by code from the user's own message, never by
  the model or by tool content.
- **Logging:** message text and reminder text are never logged.
- **Cost guardrail:** an AWS Budget with SNS alerts.

## Known gaps (see docs/general-purpose-plan.md)

- No PII redaction or vault yet (Phase 4): avoid sending ID numbers or
  credentials.
- No inbound channel yet: the Signal relay is Phase 3.
- Event metadata in AgentCore Memory is not covered by the customer key: never
  put sensitive values in it.
