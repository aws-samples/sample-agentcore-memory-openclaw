"""Environment variable names and tunables for the agent runtime."""

from __future__ import annotations

import os

# --- HTTP contract (AgentCore Runtime) ----------------------------------------
PING_PATH = "/ping"
INVOCATIONS_PATH = "/invocations"
DEFAULT_PORT = 8080

# --- Environment variables (injected by the CloudFormation template) ----------
MODEL_ID_ENV = "MODEL_ID"
MEMORY_ID_ENV = "MEMORY_ID"
ENABLE_PROMPT_CACHE_ENV = "ENABLE_PROMPT_CACHE"
CRON_SCHEDULER_ROLE_ARN_ENV = "CRON_SCHEDULER_ROLE_ARN"
CRON_INVOKER_FUNCTION_ARN_ENV = "CRON_INVOKER_FUNCTION_ARN"
CRON_SCHEDULER_GROUP_ENV = "CRON_SCHEDULER_GROUP"
USER_TIMEZONE_ENV = "USER_TIMEZONE"

DEFAULT_MODEL_ID = "us.anthropic.claude-haiku-4-5-20251001-v1:0"
DEFAULT_PROMPT_CACHE = True
# The owner's IANA timezone: reminders and "now" are local wall-clock times.
DEFAULT_TIMEZONE = "America/Los_Angeles"

# --- Conversation -----------------------------------------------------------------
# Earlier turns of the current session replayed to the model (one turn = the
# user's message plus Andy's reply).
HISTORY_TURNS = 10
# Room for long replies (and for models whose thinking counts toward max tokens).
CHAT_MAX_TOKENS = 8192
REMINDER_MAX_TOKENS = 2048

# --- Memory retrieval / assembly bounds ---------------------------------------
MAX_MEMORIES_IN_CONTEXT = 50
MEMORY_RETRIEVE_TIMEOUT_SECONDS = 3.0

# --- Invocation types ----------------------------------------------------------
# The Cron Lambda sends invocation_type="cron" for scheduled reminder fires.
CRON_INVOCATION_TYPE = "cron"

# Directory holding the persona markdown files (the container's /app).
CONFIG_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def prompt_cache_enabled() -> bool:
    """Resolve ``ENABLE_PROMPT_CACHE`` (default true).

    Returns:
        ``True`` unless the variable is set to a falsy token.
    """
    raw = os.environ.get(ENABLE_PROMPT_CACHE_ENV)
    if raw is None:
        return DEFAULT_PROMPT_CACHE
    return raw.strip().lower() not in ("0", "false", "no", "off")
