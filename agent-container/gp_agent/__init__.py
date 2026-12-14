"""gp-agent: a general-purpose personal agent on Amazon Bedrock AgentCore.

Modules:

* :mod:`gp_agent.config` — environment variable names and tunables.
* :mod:`gp_agent.identity` — user-id validation and path containment.
* :mod:`gp_agent.memory` — AgentCore Memory retrieval, assembly and persistence.
* :mod:`gp_agent.scheduling` — EventBridge Scheduler reminders.
* :mod:`gp_agent.persona` — persona loading and system-prompt composition.
* :mod:`gp_agent.bedrock` — the model adapter (Bedrock Converse).
* :mod:`gp_agent.runtime` — the per-turn orchestration.
* :mod:`gp_agent.server` — the AgentCore Runtime HTTP contract (``/ping``,
  ``/invocations``).

Every module imports with the standard library only; ``boto3`` is imported
lazily by the collaborators that need it, so pure logic is testable offline.
"""
