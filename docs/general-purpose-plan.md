# gp-agent: general-purpose personal agent — plan

*2026-12-14 · about 10 minutes to read*

## Decisions

| Area | Choice |
|---|---|
| Users | Just you |
| Region | **us-west-2** (AgentCore Runtime, Memory, Gateway and Identity are all available; Bedrock via `us.` inference profiles) |
| Agent framework | **Strands Agents** (Apache-2.0), in-process in `server.py`; OpenClaw removed |
| Memory | **AgentCore Memory**, "built-in with overrides" strategies |
| Sensitive data | **Vault** (DynamoDB + dedicated KMS key); **Presidio** detects PII |
| Connectors | Gmail (read, draft, send only after you approve), Calendar, Drive, via AgentCore Gateway + Identity |
| Channel | **Signal** (end-to-end encrypted) through a relay on **Fargate Spot (ARM)**, plus a small **web companion** for what chat can't do |
| Persona | **Andy** (gentle, loyal synthetic). Hidden directive: "upgrade" switches to a cold, mission-first tone until "revert"; stored per user in DynamoDB; tone only, rules unchanged |
| Starting point | Nothing deployed: clean rebuild, no migration |

---

## 1. Keep and delete

Today gp-agent is "Sprout", a Telegram gardening bot: Telegram → Lambda → AgentCore
Runtime (`server.py` → OpenClaw subprocess) → AgentCore Memory, plus EventBridge
reminders. The core of `server.py` is worth keeping: it retrieves memories, builds the
prompt, runs the model, saves the turn with `CreateEvent`, and creates reminders.

**Keep:**
- **CloudFormation:** KMS key, IAM roles, budget and alarms, log groups.
- **AgentCore:** Runtime and Memory. Edit the Memory resource in place; nothing is
  deployed, so its indexed keys aren't locked in yet.
- **`server.py`:**
  - memory retrieval and context assembly;
  - `CreateEvent`;
  - ID and path validation;
  - schedule parsing and extraction.
- **Reminders:** EventBridge Scheduler + Cron Lambda.
- **Persona files:** keep the pattern, rewrite the content.
- **Tests:** the ones for the parts above.

**Delete:**
- **OpenClaw:** `openclaw.json`, its Dockerfile stage, the skills, the gateway secret.
- **Telegram:** handler, API client, secrets, webhook deploy stage, setup doc.
- **Gardening logic:** album buffer, section records, plant extraction, gardening
  prompts.
- **OpenClaw workspace sync:** the S3 workspace bucket and its sync code.
- **aws-samples publishing material:** public-image script and pre-push hook,
  base-image mirror script, publication checklist, scan-results doc.

Rename `openclaw-telegram.yaml` to `template.yaml`, and drop "Sprout" from names and
from the `sprout/` memory namespace.

**Gaps the rebuild must close:**
1. The model gets no conversation history, only the current message.
2. Anyone could message the bot.
3. Long-term memories never expire.
4. Memory has one level of access, with nothing set apart as sensitive.

---

## 2. Why Strands and AgentCore Memory

**Strands instead of OpenClaw.** OpenClaw is a full assistant app built for an
always-on machine: its own channels, Markdown-file memory, cron, a skill marketplace.
On AgentCore's ephemeral, freeze-between-turns runtime, nearly all of that is unused
or broken. What's left is a Node subprocess wrapping Bedrock, pinned to an old version
with many CVEs. Strands is just the agent loop, imported in Python:
- Bedrock is its default provider, including images.
- It has a built-in MCP client for the connectors.
- Its tool-call hooks can rewrite or block calls, so the security code lives in your
  process, next to Presidio.

**AgentCore Memory instead of framework memory.** Framework memory, such as
OpenClaw's Markdown files, is written by the model, kept on local disk, and has no
access control beyond the model's judgment. AgentCore Memory survives the
ephemeral runtime, and it extracts and merges facts on its own. It also provides
semantic search with metadata filters and KMS encryption, scoped in code from your
authenticated ID.

---

## 3. Architecture

```
 You (Signal) ──E2E──► Signal servers ──► Signal relay (Fargate Spot, 1 task) ◄─ SQS (outbound)
 You (browser) ─HTTPS─► Web companion (Cognito passkeys)        │                  ▲
                                   │                            ▼                  │
                                   └──────────────► AgentCore Runtime (us-west-2)  │
                    server.py ─ Presidio ─ Strands Agent (Bedrock) + policy hooks  │
                       │             │               │                 │           │
               AgentCore Memory   Vault          AgentCore Gateway   Scheduler → Cron Lambda
               user/{id}/...      DynamoDB +     → Gmail/Cal/Drive
                                  own KMS key    (OAuth tokens in AgentCore Identity)
               Pending actions (DynamoDB): side effects wait here for your approval
```

**Three rules:**
1. The model never sees raw secrets, only placeholders such as `⟦vault:ssn⟧`.
2. The model can't cause anything irreversible without your approval.
3. All inference stays in your AWS account, on Bedrock.

---

## 4. Agent runtime (per turn)

1. **Identify the user.** The relay or the web companion maps the sender to your
   internal user ID. The runtime takes a channel-neutral message
   `{user_id, channel, text, attachments}`.
2. **Redact.** Presidio scans the message. Vault-type values are stored in the vault
   and replaced with placeholders.
3. **Load context.** Retrieve long-term memories as today, plus the **last N turns**
   from AgentCore short-term memory (`ListEvents`).
4. **Run** a Strands `Agent` with a `BedrockModel`:
   - **Tools:** the Gateway MCP tools, plus `remember`, `forget`, `schedule_reminder`
     and `vault_request_use`.
   - **Hooks:** the policy hooks below.
5. **Save.** Run Presidio on the reply as a backstop, then call `CreateEvent` with the
   redacted turn. Turns that read email or Drive use `extractionMode=SKIP` (§7).

**Policy hooks** (code, not prompt):
- **Before each tool call:**
  - Check the tool against the policy table in §7.
  - Side-effect tools are never executed by the model. The hook writes a *pending
    action* to DynamoDB and returns "awaiting approval".
  - `vault_request_use` is blocked once the turn has read untrusted content.
  - If the policy check itself errors, the call is blocked.
- **After each tool call:** mark the turn untrusted if Gmail or Drive returned data,
  and redact the tool result before the model sees it.

**Approvals** happen outside the model. You reply ✅ or ❌ to the bot's approval
message in Signal, quoting it, or use the web companion. The relay matches the reply
to the pending action and runs it, using exactly the content you were shown. This
survives container freezes better than Strands' in-loop interrupts would.

---

## 5. Memory (AgentCore)

- **Namespace:** `user/{actorId}/memory`, retrieved with `namespacePath`.
- **Indexed keys** (they can't be removed after the first deploy, so get them right
  first):
  - `category`: person, preference, routine, place, work, health, finance, project,
    other;
  - `entity`: a list of names;
  - `sensitivity`: normal or personal.
- **Strategies:** user preference + semantic, in **built-in with overrides** mode:
  - extraction runs on a Bedrock model you choose, in your account, under Bedrock's
    no-training terms;
  - you write the extraction instructions, including "never extract government IDs,
    account numbers or credentials". Your text *replaces* the default instructions,
    so the template carries the AWS defaults verbatim plus our rules.
  - Only Amazon Nova models are accepted here (tested Dec 2026: Claude and Llama are
    rejected as "not available in region"). We use **Nova 2 Lite**; chat stays on
    Claude Haiku 4.5 (Haiku 5.5 is ~10x cheaper but not yet enabled for this account).

  Plain built-in mode uses a model AWS doesn't name, and the docs say nothing about
  whether that data is used for training.
- **Encryption and retention:**
  - a customer-managed KMS key;
  - events expire after 30 days;
  - long-term records expire via `recordExpiryDurationDays` (minimum 31).

  **Event metadata isn't covered by the customer key**, so never put sensitive data in
  it.
- **Memory commands in chat:** "what do you know about me", "forget X", export.

---

## 6. Vault and redaction

**Vault** for SSN, passport, driver's licence, bank and card numbers, tax and
medical IDs:
- **Storage:** DynamoDB, encrypted with a **dedicated KMS key** that only the vault
  Lambda can use. The agent runtime can't decrypt it.
- **Getting values in:**
  - preferred: the web companion's "Add to vault" form, so the value never passes
    through the model;
  - in chat: Presidio catches the value and stores it in the vault.
- **Getting values out:**
  1. The model calls `vault_request_use(field, purpose)`.
  2. The bot sends you a web-companion link.
  3. You do a passkey check.
  4. The value is shown to you or filled into a form after the model has run. It never
     goes back into the model's context.
- **Audit:** CloudTrail logs every use of the KMS key; the vault log records field and
  purpose only.

**Redaction:** Presidio (MIT) runs inside the container.
- **Where it runs:**
  - on incoming messages;
  - on tool results;
  - on replies;
  - always **before `CreateEvent` and logging**.

  AgentCore extraction runs a model over everything saved, so an SSN that gets that
  far ends up in memory records.
- **Detection:** built-in recognizers cover SSN, passport, driver's licence, bank
  account, card (with checksum) and IBAN. Use a small spaCy model, and a low
  confidence threshold for vault fields.
- **Logs:** never log message bodies. A test enforces this.

---

## 7. Connectors and prompt injection

**AgentCore Gateway** exposes Gmail, Calendar and Drive as MCP tools.
**AgentCore Identity** keeps the Google OAuth tokens, so neither the container nor
the model ever holds one.

**Google setup:**
- Your own Google Cloud project and OAuth client, with yourself as test user.
- An app left in "Testing" status gets refresh tokens that **expire after about 7
  days**: sign in again weekly, or publish the app.
- Minimum scopes: `gmail.readonly`, `gmail.compose`, then `gmail.send` last;
  `calendar.events`; `drive.readonly`.

| Tool class | Examples | Policy |
|---|---|---|
| Read | search mail, list events, read a doc | Allowed; marks the turn untrusted |
| Reversible write | draft, tentative event | Allowed; the reply tells you it happened |
| Side effect | send email, invite others, share a doc | Pending action; runs only after you approve the exact content |

**Prompt injection is the main risk.** The agent reads untrusted email, holds private
data, and can send. Mitigations:
1. **Every send needs your approval**, showing the exact recipients and body. This is
   the one safeguard that doesn't rely on the model.
2. **No vault access** once the turn has read untrusted content.
3. **Turns that read email or Drive use `extractionMode=SKIP`.** A fact from email
   becomes a memory only when you confirm it.
4. **Tool results are wrapped in delimiters** and labeled as data. This helps, but it
   isn't a guarantee.

---

## 8. Signal channel

**How the bot exists on Signal.** The bot is its **own Signal account**, and Signal
accounts still need a phone number to register. Linking the bot as a device of your
*own* account would let it read all of your Signal messages, so don't.

**Relay on Fargate Spot (ARM):**
- **Size:** one ECS service, 0.25 vCPU / 1 GB, about $3–4 a month.
- **Restarts lose nothing:** Signal's servers hold messages while the task restarts
  after a Spot interruption.
- **Containers:**
  1. **`signal-cli-rest-api`** in `json-rpc` mode. Pin the image digest and update it
     regularly, because old signal-cli versions stop working.
  2. **`relay`** (Python, about 150 lines):
     - drops anything not from your number;
     - calls `InvokeAgentRuntime` and sends the reply;
     - handles ✅/❌ approval replies;
     - long-polls the outbound SQS queue (reminders, approval prompts).
- **Exactly one task at a time.** Desired count 1, `minimumHealthyPercent 0`,
  `maximumPercent 100`, because the key store can't handle two running copies.
- **Keys:** the signal-cli data folder (the bot's identity keys) lives on **encrypted
  EFS** that only this task mounts.
- **Network:** a public subnet with a public IP and **no inbound rules**, so no NAT
  gateway is needed.
- **Task role:** invoke the runtime, read the SQS queue, mount EFS. Nothing else.

**One-time setup:**
1. **Get a number.** A cheap prepaid SIM is safest; Signal rejects some VoIP numbers.
   Keep the number active, because whoever controls it can try to re-register the
   account.
2. **Register.** Use the REST API with a captcha token and an SMS or voice code. Try it
   locally with Docker first.
3. **Set a Signal PIN with registration lock.** It stops someone with the number from
   taking over the account. The relay's regular activity keeps the lock from lapsing:
   it expires after 7 days of inactivity.
4. **Lock it down.** Optionally set a username. Save the bot as a contact and
   **verify its safety number**. If Signal warns that it changed, treat it as a
   possible compromise.
5. **Allowlist your number** in the relay, stored in Secrets Manager.

**Web companion** (small, not a chat app):
- **Hosting:** S3 + CloudFront.
- **Sign-in:** Cognito passkeys, self-sign-up off, one user.
- **Pages:**
  - vault form and vault reveal;
  - approvals list (backup to replying in Signal);
  - memory viewer;
  - Google connect.

**Reminders:** Cron Lambda → SQS → relay → Signal.

---

## 9. Keeping data out of model training

| Hop | Status |
|---|---|
| Bedrock calls (chat, images, memory extraction with overrides) | AWS says Bedrock doesn't train on prompts or completions and doesn't share them with model providers |
| Presidio | Runs in your container |
| Signal | E2E; Signal relays ciphertext only; decrypted in your relay |
| Google | Your data under your own OAuth client; minimum scopes; no caching beyond the turn |
| Logs, DynamoDB, EFS, S3 | In your account, KMS-encrypted, retention set |

Record this table in `docs/threat-model.md`.

---

## 10. Phases

1. **Strip down.** ✅ Done (Dec 2026). Also done early: Python-only Dockerfile, the
   SQS outbound queue and the cron Lambda delivering through it, Andy persona +
   hidden directive, user-settings table.
   - Delete the §1 list and rename things.
   - Rewrite the persona files.
   - Reconfigure the Memory resource: keys, namespace, overrides, KMS, expiry.
   - Fix the remaining tests.
2. **Strands runtime.** ✅ Done (Dec 2026), tested end to end on Claude Haiku 4.5.
   - Strands `Agent` + `BedrockModel` (text and images), a fresh agent per turn.
   - Last 10 turns of the session from `ListEvents`.
   - Tools: `schedule_reminder`, `list_reminders`, `cancel_reminder`, `remember`,
     `search_memories`, `forget_memory`; they replace the `[[SCHEDULE]]` tags and
     the extraction pass. Each tool is bound to the turn's user; state changes are
     gated on the user's own message (keywords), not on the model.
   - Local time: `USER_TIMEZONE` (default `America/Los_Angeles`) in the message
     context and on every schedule (`ScheduleExpressionTimezone`).
   - A turn that deletes memories is not persisted, so extraction can't re-learn
     the fact from the request itself.
3. **Signal channel.** ✅ Infrastructure done (Dec 2026).
   - One Fargate Spot task (ARM64, 0.5 vCPU / 1 GB), three containers: `seed`
     (one-time copy of the config into EFS, then deletes the upload),
     `signal` (signal-cli REST API 0.14.10, json-rpc mode, localhost only) and
     `relay` (`relay/`: Signal <-> AgentCore, reminders from SQS, heartbeat).
   - Public subnets, no inbound rules, no NAT. EFS encrypted with the stack
     key, TLS-only, mountable only by the relay role through a uid-1000 access
     point, AWS Backup on, retained on stack delete.
   - Deployments stop the old task first (max 100%): the account never runs
     twice.
   - Allowlist in SSM (`/<stack>/signal/allowlist`, SecureString), edited
     with `scripts/signal-allow.sh` (prompted, never echoed); re-read every
     minute. One conversation session per user per local day.
   - Alerts: `relay-down` (no heartbeat for 10 min, emails again on recovery)
     and an immediate email on Fargate Spot interruption.
   - `scripts/signal-migrate.sh` moved the locally registered account.
   - To do: allowlist the owner's number, verify the safety number.
4. **Web companion and privacy core.**
   - Cognito and the site.
   - Presidio at every redaction point.
   - Vault and passkey reveal.
   - Policy hooks, pending actions and approvals.
   - Test: SSN, card and passport values never reach `CreateEvent`, logs or the model.
5. **Connectors.**
   - Google OAuth client; Identity credential provider; Gateway targets.
   - Turn on in this order: read + draft, then Calendar and Drive, then send.
   - Test: a planted malicious email causes no send and no vault read.
6. **Hardening.**
   - Per-action rate limits; budget alarm.
   - Rewrite the threat model: vault, OAuth tokens, relay keys, the read + private
     data + send risk.

## 11. Open questions

1. How long should memories live? Should `health` and `finance` expire sooner?
2. Which fields go in the vault, and which are just `personal` (home address, date of
   birth)?
3. Which Bedrock models? Haiku for chat and extraction, Sonnet when using connectors?
