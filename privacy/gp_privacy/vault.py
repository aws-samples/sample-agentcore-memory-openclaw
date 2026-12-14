"""Redact-and-store: the one function both the relay and the runtime call.

Sensitive values found in text are stored in the vault (through the
vault-store Lambda) and replaced with ``⟦vault:<label>⟧``. If the vault can't
be reached, values are still masked (``⟦redacted:<kind>⟧``) and simply not
stored: the raw value never continues downstream.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from typing import Any, Optional

from .detect import Finding, apply_placeholders, find_sensitive, placeholder

logger = logging.getLogger("gp_privacy.vault")


@dataclass(frozen=True)
class Redaction:
    label: str
    kind: str
    stored: bool

    def to_dict(self) -> dict[str, Any]:
        return {"label": self.label, "kind": self.kind, "stored": self.stored}


class VaultClient:
    """Invokes a vault Lambda (store/list on vault-store; admin ops on vault-admin)."""

    def __init__(self, lambda_client: Any, function_name: str) -> None:
        self._lambda = lambda_client
        self.function_name = function_name

    def call(self, op: str, user_id: str, **fields: Any) -> dict[str, Any]:
        try:
            response = self._lambda.invoke(
                FunctionName=self.function_name,
                Payload=json.dumps({"op": op, "user_id": user_id, **fields}).encode(),
            )
            if response.get("FunctionError"):
                logger.error("Vault %s failed inside the function", op)
                return {"ok": False, "error": "VAULT_ERROR"}
            result = json.loads(response["Payload"].read() or b"{}")
            return result if isinstance(result, dict) else {"ok": False, "error": "VAULT_ERROR"}
        except Exception as exc:  # noqa: BLE001
            logger.error("Vault %s call failed (%s)", op, type(exc).__name__)
            return {"ok": False, "error": "VAULT_UNAVAILABLE"}

    def store(self, user_id: str, findings: list[Finding]) -> Optional[list[str]]:
        result = self.call("store", user_id, items=[{"kind": f.kind, "value": f.value} for f in findings])
        labels = result.get("labels") if result.get("ok") else None
        if not isinstance(labels, list) or len(labels) != len(findings):
            return None
        return [str(label) for label in labels]


def redact_and_store(text: str, user_id: str, vault: Optional[VaultClient]) -> tuple[str, list[Redaction]]:
    """Return ``(safe_text, redactions)``. Never raises; never returns a raw value."""
    findings = find_sensitive(text)
    if not findings:
        return text, []
    storable = [f for f in findings if f.stored]
    labels = vault.store(user_id, storable) if (vault and storable) else None
    label_for = dict(zip((id(f) for f in storable), labels)) if labels else {}
    replacements: list[tuple[Finding, str]] = []
    redactions: list[Redaction] = []
    for finding in findings:
        label = label_for.get(id(finding))
        if label:
            replacements.append((finding, placeholder(label)))
            redactions.append(Redaction(label, finding.kind, True))
        else:
            replacements.append((finding, placeholder(finding.kind, stored=False)))
            redactions.append(Redaction(finding.kind, finding.kind, False))
    if storable and not labels:
        logger.warning("Vault unavailable: masked %d value(s) without storing them", len(storable))
    return apply_placeholders(text, replacements), redactions


def privacy_note(redactions: list[Redaction]) -> str:
    """Context for the model after values were taken out of the user's message."""
    if not redactions:
        return ""
    stored = [r for r in redactions if r.stored]
    lost = [r for r in redactions if not r.stored and r.kind != "one_time_code"]
    parts = ["\n\n[Privacy:"]
    if stored:
        tokens = ", ".join(placeholder(r.label) for r in stored)
        parts.append(
            f" sensitive values in this message were saved to the encrypted vault and replaced with {tokens}."
            " You never see the values. Confirm briefly that it's stored. The user can view it on their phone"
            " with: /vault reveal <label> <PIN> (if no PIN is set yet: /vault pin <6+ digits>)."
        )
    if lost:
        parts.append(" Some sensitive values were masked but could NOT be saved; tell the user to resend them later.")
    if any(r.kind == "one_time_code" for r in redactions):
        parts.append(" A one-time code was masked and not kept.")
    parts.append("]")
    return "".join(parts)
