# gp-agent

**Andy**: a private, general-purpose personal agent that remembers what you tell
it. It runs on Amazon Bedrock AgentCore and you talk to it over Signal.

> Status: under construction. Phases 1–3 (core, Strands runtime, Signal
> relay), the privacy core (vault, redaction) and the Google connectors
> (Gmail, Calendar, Drive) are done. Next: calendar invites and Drive sharing
> behind the same approvals; see
> [`docs/general-purpose-plan.md`](docs/general-purpose-plan.md).

## How it works

```
Signal app ──E2EE──▶ Signal relay (Fargate Spot, Phase 3)
                          │ InvokeAgentRuntime
                          ▼
                AgentCore Runtime: gp_agent container
                  ├─ AgentCore Memory (KMS, user/{id}/memory)
                  ├─ Bedrock (chat model)
                  └─ EventBridge Scheduler (reminders)
                                │
                     cron Lambda ─▶ SQS outbound ─▶ relay ─▶ Signal
```

- **Memory.** Each turn recalls relevant long-term facts and saves the exchange.
  AgentCore Memory extracts durable facts using a Bedrock model you choose, with
  instructions that forbid storing ID numbers, account numbers or credentials.
- **Reminders.** Andy creates one-off or recurring EventBridge schedules. When
  one fires, the cron Lambda runs a reminder turn and queues the text for the
  Signal relay.
- **Persona.** Andy is a gentle, loyal synthetic. A hidden directive switches
  him to an "upgraded" cold, mission-first tone until you revert it. Only the
  tone changes; the rules stay the same.

## Repository layout

| Path | What it is |
| --- | --- |
| `agent-container/gp_agent/` | The agent: HTTP contract, per-turn runtime, memory, reminders, persona |
| `agent-container/*.md` | Persona and operating rules (the system prompt) |
| `lambdas/cron/` | Reminder Lambda (runtime → SQS outbound queue) |
| `relay/` | Signal relay (Fargate): Signal ↔ runtime, reminder delivery, heartbeat |
| `privacy/gp_privacy/` | Sensitive-data detection and redact-and-store (shared by relay and runtime) |
| `lambdas/google_connect/` | Google sign-in endpoint (function URL) for AgentCore Identity |
| `lambdas/vault/` | Vault Lambdas: `vault-store` (runtime + relay) and `vault-admin` (relay only) |
| `template.yaml` | CloudFormation: runtime, memory, KMS, settings table, queue, scheduler, alarms, budget |
| `scripts/deploy.sh` | Build, push and deploy |
| `scripts/signal-migrate.sh` | Move a locally registered Signal account into the relay's encrypted EFS |
| `scripts/signal-allow.sh` | Allow a Signal sender (prompts for the number; never echoed) |
| `docs/general-purpose-plan.md` | Architecture and roadmap |

## Deploy

Prerequisites: AWS CLI (authenticated, e.g. `aws sso login`), Docker with
buildx, Python 3.12+, and Bedrock model access in your region.

```bash
cp .env.example .env    # region defaults to us-west-2
./scripts/deploy.sh
```

Then connect Signal (once):

1. Register a number with signal-cli locally (e.g. the
   `bbernhard/signal-cli-rest-api` container) and set a registration PIN.
2. `scripts/signal-migrate.sh` stops the local container and hands the account
   to the relay. Keep the local folder as an offline backup only.
3. `scripts/signal-allow.sh` adds your own number to the allowlist.

Set `ALERT_EMAIL` in `.env` and confirm the subscription email to get budget,
relay-down and Spot-interruption alerts.

## Test

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install boto3 pytest hypothesis
(cd agent-container && pytest -q)
(cd lambdas/cron && pytest -q)
pip install websockets && (cd relay && pytest -q)
(cd privacy && pytest -q) && (cd lambdas/vault && pytest -q) && (cd lambdas/google_connect && pytest -q)
```

## Privacy

- Bedrock doesn't use prompts or completions to train models, and memory
  extraction runs on a model you pick, in your account.
- Memory, settings and the outbound queue are encrypted with a customer-managed
  KMS key. Records and events expire (`MEMORY_RECORD_EXPIRY_DAYS`,
  `EVENT_EXPIRY_DAYS`).
- Logs never contain message text, and every log group masks SSNs, cards and
  similar numbers as a backstop.
- Sensitive numbers you send (SSN, cards, bank accounts, passport...) go to an
  encrypted vault before Andy sees them; Andy only gets a placeholder. Values
  come back only through `/vault reveal <label> <PIN>` on Signal.
- Google tokens stay in AgentCore Identity. Email, calendar and Drive content
  is treated as untrusted, and an email goes out only after you reply ✅.

## License

MIT-0. See [LICENSE](LICENSE).
