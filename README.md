# gp-agent

**Andy**: a private, general-purpose personal agent that remembers what you tell
it. It runs on Amazon Bedrock AgentCore and you talk to it over Signal.

> Status: under construction. Phase 1 (clean core) is done. The Signal relay,
> Strands runtime, vault and Google connectors are planned; see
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
| `template.yaml` | CloudFormation: runtime, memory, KMS, settings table, queue, scheduler, alarms, budget |
| `scripts/deploy.sh` | Build, push and deploy |
| `docs/general-purpose-plan.md` | Architecture and roadmap |

## Deploy

Prerequisites: AWS CLI (authenticated, e.g. `aws sso login`), Docker with
buildx, Python 3.12+, and Bedrock model access in your region.

```bash
cp .env.example .env    # region defaults to us-west-2
./scripts/deploy.sh
```

The stack outputs `RuntimeArn` and `OutboundQueueUrl`, which the Signal relay
uses.

## Test

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install boto3 pytest hypothesis
(cd agent-container && pytest -q)
(cd lambdas/cron && pytest -q)
```

## Privacy

- Bedrock doesn't use prompts or completions to train models, and memory
  extraction runs on a model you pick, in your account.
- Memory, settings and the outbound queue are encrypted with a customer-managed
  KMS key. Records and events expire (`MEMORY_RECORD_EXPIRY_DAYS`,
  `EVENT_EXPIRY_DAYS`).
- Logs never contain message text.
- Not yet built: Presidio redaction and the vault for SSNs and similar values
  (Phase 4). Until then, don't send Andy sensitive numbers.

## License

MIT-0. See [LICENSE](LICENSE).
