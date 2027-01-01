"""Safety, privacy-masking, and governance guardrails."""
from __future__ import annotations
import re
from app.config import settings
from app.policies.taxonomy import TransactionType, validate_category_for_type

_IBAN_RE = re.compile(r"\b([A-Z]{2}\d{2})(?:[\s-]*[A-Z0-9*]){10,30}\b")
_CARD_RE = re.compile(r"\b(?:\d{4}[\s-]?){3}\d{1,7}\b")
_SEPA_REF_RE = re.compile(r"\b(KREF|MREF|CRED|EREF)([:+])([^\s|;,]+)", re.IGNORECASE)
_ACCOUNT_NO_RE = re.compile(
    r"(Vertr-?Kontonr\.?|Kontonr\.?|Kontonummer|Beitragsnr\.?|Kunden-?Nr\.?|Account\s*(?:No\.?|Number))\s*([:#]?\s*[A-Z0-9*-]{5,24})",
    re.IGNORECASE,
)
_CARD_LABEL_RE = re.compile(r"(Kartennr\.?\s*)(\d[\d\s-]{10,20}\d)", re.IGNORECASE)
_API_KEY_RE = re.compile(r"\b(AIza[0-9A-Za-z_\-]{20,}|sk-[0-9A-Za-z_\-]{20,})\b")

def mask_sensitive_text(text: str | None) -> str | None:
    if text is None:
        return None
    s = str(text)
    if not s:
        return s

    def _mask_iban(m: re.Match[str]) -> str:
        c = re.sub(r"[\s-]+", "", m.group(0)).upper()
        return m.group(0) if len(c) < 12 else f"{c[:4]} **** **** {c[-4:]}"

    def _mask_card(m: re.Match[str]) -> str:
        d = re.sub(r"\D+", "", m.group(0))
        return f"**** **** **** {d[-4:]}" if 13 <= len(d) <= 19 else m.group(0)

    def _mask_card_label(m: re.Match[str]) -> str:
        d = re.sub(r"\D+", "", m.group(2))
        return f"{m.group(1)}**** **** **** {d[-4:]}"

    def _mask_acct(m: re.Match[str]) -> str:
        v = m.group(2).strip()
        return f"{m.group(1)} ****{v[-4:] if len(v) >= 4 else ''}"

    s = _API_KEY_RE.sub("[REDACTED_KEY]", s)
    s = _IBAN_RE.sub(_mask_iban, s)
    s = _CARD_LABEL_RE.sub(_mask_card_label, s)
    s = _CARD_RE.sub(_mask_card, s)
    s = _SEPA_REF_RE.sub(r"\1\2[REDACTED]", s)
    s = _ACCOUNT_NO_RE.sub(_mask_acct, s)
    return s

def mask_own_account_aliases(text: str | None, own_aliases: list[str] | tuple[str, ...] | None) -> str | None:
    """Replace any configured own-account alias (case-insensitive) with neutral wording."""
    if text is None or not own_aliases:
        return text
    s = str(text)
    if not s:
        return s
    # Replace longest aliases first to avoid partial substring remnants.
    cleaned = sorted({a.strip() for a in own_aliases if a and len(a.strip()) >= 3}, key=len, reverse=True)
    for alias in cleaned:
        s = re.sub(re.escape(alias), "own-account alias", s, flags=re.IGNORECASE)
    return s

def contains_unmasked_sensitive_data(text: str | None) -> bool:
    if not text:
        return False
    if _API_KEY_RE.search(text):
        return True
    for m in _IBAN_RE.finditer(text):
        c = re.sub(r"[\s-]+", "", m.group(0))
        if "*" not in c and len(c) >= 15:
            return True
    for m in _CARD_RE.finditer(text):
        if 13 <= len(re.sub(r"\D+", "", m.group(0))) <= 19:
            return True
    return False

def enforce_response_safety(transaction_type: TransactionType, category: str | None, evidence_texts: list[str]) -> list[str]:
    warnings: list[str] = []
    ok, reason = validate_category_for_type(transaction_type, category)
    if not ok and reason:
        warnings.append(f"SAFETY_TAXONOMY_VIOLATION: {reason}")
    if any(contains_unmasked_sensitive_data(t) for t in evidence_texts):
        warnings.append("SAFETY_MASKING_APPLIED: Sensitive pattern detected and masked.")
    return warnings

def build_governance_metadata() -> dict[str, object]:
    return {
        "writes_to_ledger": settings.allow_ledger_writes,
        "sends_telegram": settings.allow_telegram_send,
        "auto_promotes_knowledge": settings.allow_auto_knowledge_promotion,
        "uses_external_ai": settings.allow_external_ai,
        "final_decision_authority": settings.final_decision_authority,
    }
