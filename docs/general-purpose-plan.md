# gp-agent: general-purpose personal agent — plan

*2026-12-14 · about 10 minutes to read*

## Decisions

| Area | Choice |
|---|---|
| Users | Just you |
| Region | **us-west-2** (AgentCore Runtime, Memory, Gateway and Identity are all available; Bedrock via `us.` inference profiles) |
| Agent framework | **Strands Agents** (Apache-2.0), in-process in `server.py`; OpenClaw removed |
| Memory | **AgentCore Memory**, "built-in with overrides" strategies |
| Sensitive data | **Vault** (DynamoDB + dedicated KMS key); regex + checksum detection (§6) |
| Connectors | Gmail (read, draft, send only after you approve), Calendar, Drive: direct REST calls, tokens in AgentCore Identity (§7) |
| Channel | **Signal** (end-to-end encrypted) through a relay on **Fargate Spot (ARM)**; no web companion |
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
  process, next to the redaction code.

**AgentCore Memory instead of framework memory.** Framework memory, such as
OpenClaw's Markdown files, is written by the model, kept on local disk, and has no
access control beyond the model's judgment. AgentCore Memory survives the
ephemeral runtime, and it extracts and merges facts on its own. It also provides
semantic search with metadata filters and KMS encryption, scoped in code from your
authenticated ID.

---

## 3. Architecture (as built)

```
 You (Signal) ──E2E──► Signal servers ──► Signal relay (Fargate Spot, 1 task) ◄─ SQS (outbound)
                                            │  /vault commands → vault-admin Lambda     ▲
                                            │  redact → vault-store Lambda              │
                                            ▼                                           │
                         AgentCore Runtime (us-west-2): server.py ─ Strands Agent       │
                         (Bedrock) + tools, redaction backstop                          │
                  │              │                 │                    │               │
          AgentCore Memory     Vault            Gmail/Calendar/Drive   Scheduler → Cron Lambda
          user/{id}/...        DynamoDB +       REST (tokens from AgentCore Identity;
                               own KMS key      sign-in via google-connect Lambda)
          State table (DynamoDB): sign-in codes; the emails waiting for your 👍
```

**Three rules:**
1. The model never sees raw secrets, only placeholders such as `⟦vault:ssn⟧`.
2. The model can't cause anything irreversible without your approval.
3. All inference stays in your AWS account, on Bedrock.

---

## 4. Agent runtime (per turn)

*As built, the "policy hooks" below live inside the tools themselves
(`tools.py`), and approvals are matched by the runtime; see §6 and §7.*

1. **Identify the user.** The relay maps the sender to your internal user ID. The
   runtime takes `{user_id, channel, message, images}`.
2. **Redact.** The detector (§6) scans the message. Vault-type values are stored in
   the vault and replaced with placeholders.
3. **Load context.** Retrieve long-term memories as today, plus the **last N turns**
   from AgentCore short-term memory (`ListEvents`).
4. **Run** a Strands `Agent` with a `BedrockModel`:
   - **Tools:** the Gateway MCP tools, plus `remember`, `forget`, `schedule_reminder`
     and `vault_request_use`.
   - **Hooks:** the policy hooks below.
5. **Save.** Redact the reply as a backstop, then call `CreateEvent` with the
   redacted turn. Turns that read email or Drive are saved as blob events, which
   long-term extraction skips (§7).

**Policy hooks** (code, not prompt):
- **Before each tool call:**
  - Check the tool against the policy table in §7.
  - Side-effect tools are never executed by the model. The hook writes a *pending
    action* to DynamoDB and returns "awaiting approval".
  - `vault_request_use` is blocked once the turn has read untrusted content.
  - If the policy check itself errors, the call is blocked.
- **After each tool call:** mark the turn untrusted if Gmail or Drive returned data,
  and redact the tool result before the model sees it.

**Approvals** happen outside the model. You react with 👍 or 👎 to the message in
Signal that shows the action. Each action has its own random id, which the runtime
returns next to that message's text; the relay remembers which Signal message shows
which id, and sends the id back on your reaction. The runtime then runs exactly the
content you were shown. Reactions to other messages, and typed replies, approve
nothing. This survives container freezes better than Strands' in-loop interrupts would.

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

*Built in Phase 4a (Dec 2026). Signal is the only interface; there is no web
companion.*

**Detection** (`privacy/gp_privacy/detect.py`): regex plus checksum recognizers
for SSN/ITIN, payment cards (Luhn), bank accounts (with context), IBAN (mod-97),
passport and driver's licence numbers (with context), passwords/PINs (with
context; a digit, symbol or quotes required), API keys and private keys.
One-time codes are masked but never stored. Names, addresses, phone numbers and
emails are deliberately left alone (Andy needs them). Presidio was dropped: it
pulls in spaCy for no gain on structured identifiers.

**Where it runs** (fail closed: if the vault is down, values are still masked):
1. the Signal relay, before anything is forwarded to the runtime;
2. the runtime, as a backstop on the inbound message, the reply (e.g. a number
   read off a photo) and reminder text, so nothing raw reaches the model,
   `CreateEvent`, memory extraction or logs.

**Vault:**
- DynamoDB `<stack>-vault`; each value is encrypted with a **dedicated KMS
  key** (encryption context: user id and label). The account itself can manage
  the key but has no use permissions: only the vault Lambda role can
  encrypt/decrypt, so even an admin login gets `AccessDenied`.
- Two functions from one handler (`lambdas/vault/`):
  - `vault-store` (`store`, `list`): never returns a value. The runtime can
    call only this one, so model-driven code can put secrets in but never read
    them.
  - `vault-admin` (`add`, `list`, `reveal`, `delete`, `set_pin`): callable
    only by the relay.
- Placeholders: `⟦vault:ssn⟧`, `⟦vault:card-1111⟧` (last four only for cards,
  bank accounts and IBANs).

**Access over Signal** (`/vault` commands are handled by the relay and never
reach the model or memory):
- `/vault list`, `/vault add <label> <value>`, `/vault reveal <label> <PIN>`,
  `/vault delete <label> <PIN>`, `/vault pin <new>` / `<old> <new>`.
- PIN: 6–12 digits, PBKDF2-SHA256 (310k iterations, random salt); 5 wrong
  PINs lock the vault for an hour.
- A revealed value is remote-deleted from the chat after 2 minutes. The
  pending delete is saved on the encrypted Signal volume, so a relay restart
  still deletes it (late, if the relay was down when it was due).

**Audit:** email on every reveal and on 2+ wrong PINs in 15 minutes
(CloudWatch metric filters on the vault-admin log); CloudTrail records every
use of the vault key.

**Logs:** code never logs message bodies or values. As a backstop, every log
group (including the AgentCore-managed runtime group, set by `deploy.sh`) has a
CloudWatch Logs data-protection policy masking SSN, ITIN, card, bank account,
passport, driver's licence and AWS secret keys.

---

## 7. Connectors and prompt injection

*Phase 5a built Dec 2026: Gmail, Calendar, Drive.*

**Tokens: AgentCore Identity**, not our code, holds the Google OAuth tokens:
- Its token vault stores and refreshes them, and a `GoogleOauth2` credential
  provider holds the client secret in Secrets Manager.
- Each turn, the runtime gets a short-lived access token with
  `GetWorkloadAccessTokenForUserId` and then `GetResourceOauth2Token`
  (`USER_FEDERATION`, `access_type=offline`).
- The model never sees the token, and it is never logged.

**Direct REST calls, not AgentCore Gateway.** The tools are plain Strands tools
that call the Gmail, Calendar and Drive APIs. This keeps policy in our code:
untrusted wrapping, masking, approvals and the no-memory rule. A Gateway would
add another inbound auth layer and OpenAPI specs while giving us less control.

**Signing in over Signal (session binding):**
1. The first time, the tool can't get a token. The runtime stores AgentCore's
   authorization URL and session under a random one-time code (state table,
   10 minutes). It then appends a link to our sign-in Lambda, `/start?n=<code>`,
   to the reply as a notice.
2. `/start` sets an HttpOnly cookie and redirects to Google.
3. Google redirects to AgentCore, which redirects to `/callback?session_id=…`.
4. The Lambda finishes the sign-in (`CompleteResourceTokenAuth`) only if
   the browser's cookie matches that session, then spends the code.

The workload identity only allows our `/callback` as a return URL. AgentCore's
hosted ConsentPortal needs an inbound IdP, which is overkill for one user.

**Google setup** (`scripts/google-setup.sh`):
- Use your own Cloud project and a Web OAuth client, with yourself as a test
  user.
- Scopes: `gmail.readonly`, `gmail.compose`, `calendar.events`,
  `drive.readonly`.
- An app in "Testing" status gets refresh tokens that **expire after 7 days**.
  Publishing it ("In production", unverified, personal use) removes the
  expiry, at the cost of an "unverified app" warning when you sign in.

| Tool | Policy |
|---|---|
| `gmail_search`, `gmail_find`, `gmail_read`, `calendar_events`, `drive_search`, `drive_read` | Allowed. Marks the turn untrusted; results are masked and wrapped in `<untrusted_data>` |
| `web_search` (AgentCore `InvokeWebSearch`, 3 per turn) | Allowed. Same untrusted handling; queries containing vault placeholders or sensitive numbers are refused |
| `read_page` (plain download, 3 per turn) | Allowed, for links from the user, a search, the news or a page just read; never an address the model wrote or a link from email. Public addresses only. Same untrusted handling |
| `gmail_draft`, `calendar_add` (own calendar, `sendUpdates=none`, no attendees) | Allowed; a notice in the reply says what happened |
| `gmail_send` | Stored with its own id (1 hour). Your 👍 on the message showing it sends exactly that email, without the model; 👎 cancels |
| `calendar_change` (move, rename, edit; `sendUpdates=none`) | Same 👍 flow, showing the current time and the change. Refused when someone else organizes the event. No deleting, no guest changes |

**Finding email.** `gmail_find` runs up to 4 Gmail searches, reads up to 40
matches and ranks their full text with SQLite FTS5 (BM25, stemming) in memory.
Nothing is stored. It can only rank what Gmail's own search returned.

**Morning calendar check.** An EventBridge schedule runs `calendar-check` at 8:00
local time. The runtime reads the next 14 days, drops frequent repeats, declined
events and anything already mentioned, and the model (no tools) picks what needs
preparing for. Most days it sends nothing. A message containing a link is dropped.

**Morning email check.** `email-check` runs at 8:10 (`gp_agent/email_check.py`).
It reads two weeks of inbox and sent conversations and raises at most three:
someone waiting for an answer, a promise with no sign it was kept, or an answer
the owner is still owed. Code
decides who wrote last and drops bulk mail; the model has no tools. Each
conversation is raised once, unless it gets a new message.

**Morning news digest.** `news-digest` runs at 8:05 local time, one section per topic.
The runtime fetches each topic's RSS/Atom sites (public addresses only), or a Bing
news search for topics without sites. The model (no tools) groups items into stories
and tags their topics and impact (1 to 5); code puts each story in the first topic it
fits. A topic summarizes 4 stories, up to 6 when that many score 4 or 5; more are named
under "Also". Minor stories (2) only fill a quiet topic, and trivia (1) is dropped. It ranks by impact,
number of trusted newsrooms, all outlets, preferred sites, then recency, and adds
titles and links from the feeds (a preferred site's, else a trusted one, without a known
paywall if possible); the model
writes a paragraph per topic. Topics live in the user-settings table and change
through `news_change`, which is refused in an untrusted turn.

**News recaps.** Each digest archives its stories in the state table for 400 days. On
Sundays (`recap_day`) the digest is a week in review: the model joins stories that are
steps in one running story, picks each topic's most important ones and narrates them in
order; each joined group is checked again by itself and split if it only shares a theme, and
code adds links. What else is new since yesterday follows. `news_catch_up` does the same for the days since the user last wrote, or
for a period they name (up to 31 days). After 3 days without a message, the digest offers it once.

**Prompt-injection mitigations:**
1. **Every send needs your 👍.** The email is shown verbatim as a separate
   plain-text Signal message, built by the tool rather than the model. It
   goes out only on your own reaction to that message, never from a reminder,
   typed text or content.
2. **No new memories in a tainted turn.** `remember` refuses. The turn is saved
   as a blob event, which stays in the conversation history, but long-term
   extraction skips it (verified: nothing was extracted).
3. **No secrets go out.** Emails and events containing vault placeholders or
   sensitive numbers are refused. The runtime can only store to the vault,
   never read it.
4. **Delimiters.** Content is wrapped in delimiters and labelled as data, and
   attempts to close the wrapper are neutralized. This helps, but it isn't a
   guarantee.

**Later (5b):** calendar invites with attendees and Drive sharing, both behind
the same 👍 flow.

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
     - handles 👍/👎 reactions to approval messages;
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
4. **Privacy core** (4a ✅ Dec 2026, Signal-only; see §6). The web companion is
   dropped; approvals for side-effect tools will happen over Signal in Phase 5.
   Original list:
   - Cognito and the site.
   - Presidio at every redaction point.
   - Vault and passkey reveal.
   - Policy hooks, pending actions and approvals.
   - Test: SSN, card and passport values never reach `CreateEvent`, logs or the model.
5. **Connectors** (5a ✅ Dec 2026: Gmail, Calendar, Drive with 👍 approvals; see §7).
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
