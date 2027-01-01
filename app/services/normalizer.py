"""Deterministic transaction normalisation without inventing missing fields."""
from __future__ import annotations
import datetime as dt
import hashlib
import re
import unicodedata
from app.models.transaction import NormalizedTransaction, TransactionRequest
from app.policies.safety import contains_unmasked_sensitive_data, mask_sensitive_text

_ISO_DATE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
_DE_DATE_RE = re.compile(r"^(\d{1,2})\.(\d{1,2})\.(\d{4})$")
_TIME_RE = re.compile(r"^(\d{2}):(\d{2})(?::(\d{2}))?$")
_EMBEDDED_DT_PATTERNS = (
    re.compile(r"\b(\d{2})-(\d{2})-(\d{4})T(\d{2}):(\d{2})(?::(\d{2}))?\b"),
    # Covers German DD.MM.YYYY HH:MM(:SS) Uhr and Bluecode/PAYONE DD.MM.YYYY HH MM
    re.compile(r"\b(\d{1,2})\.(\d{1,2})\.(\d{4})[\sT/,]+(\d{2})[:\s](\d{2})(?::(\d{2}))?(?:\s*Uhr)?\b", re.IGNORECASE),
    re.compile(r"\b(\d{4})-(\d{2})-(\d{2})[T\s](\d{2}):(\d{2})(?::(\d{2}))?\b"),
)
# Yearless German short timestamp: DD.MM HH.MM or DD.MM HH:MM (e.g. "31.07 13.11").
# Negative lookbehind/lookahead avoids matching full dates (31.07.2026) or decimal fragments.
_YEARLESS_DT_PATTERN = re.compile(r"(?<![.\d])(\d{2})\.(\d{2})\s+(\d{2})[.:](\d{2})(?![.\d])")
_YEARLESS_MAX_LOOKBACK_DAYS = 30
_KNOWN_PAYMENT_METHODS = frozenset({
    "card", "direct_debit", "sepa_transfer", "atm_cash", "bank_booking", "unknown",
})

def normalize_text(text: str | None) -> str:
    if not text:
        return ""
    s = unicodedata.normalize("NFKC", str(text)).strip().lower()
    s = s.replace("ä", "ae").replace("ö", "oe").replace("ü", "ue").replace("ß", "ss")
    s = re.sub(r"[^a-z0-9&+./\-\s]", " ", s)
    return re.sub(r"\s+", " ", s).strip()

def _parse_date(value: str | None) -> str | None:
    if not value:
        return None
    s = str(value).strip()
    m = _ISO_DATE_RE.match(s)
    if m:
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
    else:
        m = _DE_DATE_RE.match(s)
        if not m:
            return None
        d, mo, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
    try:
        return dt.date(y, mo, d).isoformat()
    except ValueError:
        return None

def _parse_time(value: str | None) -> str | None:
    if not value:
        return None
    m = _TIME_RE.match(str(value).strip())
    if not m:
        return None
    h, mi, sec = int(m.group(1)), int(m.group(2)), int(m.group(3) or 0)
    if 0 <= h <= 23 and 0 <= mi <= 59 and 0 <= sec <= 59:
        return f"{h:02d}:{mi:02d}:{sec:02d}"
    return None

def _infer_yearless_date(day: int, month: int, anchor_iso: str | None) -> str | None:
    """Infer year conservatively from surrounding booking/value date (Europe/Berlin wall date).

    Accepts only if a single candidate year in (anchor.year, anchor.year - 1) produces a valid
    calendar date within 0..30 days on or before the anchor date. Rejects invalid, future, stale,
    or ambiguous dates rather than inventing one.
    """
    if not anchor_iso:
        return None
    try:
        anchor = dt.date.fromisoformat(anchor_iso)
    except ValueError:
        return None
    matches: list[dt.date] = []
    for year in (anchor.year, anchor.year - 1):
        try:
            cand = dt.date(year, month, day)
        except ValueError:
            continue
        delta = (anchor - cand).days
        if 0 <= delta <= _YEARLESS_MAX_LOOKBACK_DAYS:
            matches.append(cand)
    return matches[0].isoformat() if len(matches) == 1 else None

def _extract_embedded_datetime(text: str, anchor_date_iso: str | None = None) -> tuple[str | None, str | None]:
    for idx, pat in enumerate(_EMBEDDED_DT_PATTERNS):
        m = pat.search(text)
        if not m:
            continue
        if idx in (0, 1):
            d, mo, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
        else:
            y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        h, mi, sec = int(m.group(4)), int(m.group(5)), int(m.group(6) or 0)
        try:
            date_iso = dt.date(y, mo, d).isoformat()
        except ValueError:
            continue
        if 0 <= h <= 23 and 0 <= mi <= 59 and 0 <= sec <= 59:
            t_iso = None if (idx == 0 and h == 0 and mi == 0 and sec == 0) else f"{h:02d}:{mi:02d}:{sec:02d}"
            return date_iso, t_iso
    if anchor_date_iso:
        for m in _YEARLESS_DT_PATTERN.finditer(text):
            d, mo, h, mi = int(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4))
            if not (0 <= h <= 23 and 0 <= mi <= 59):
                continue
            inferred = _infer_yearless_date(d, mo, anchor_date_iso)
            if inferred:
                return inferred, f"{h:02d}:{mi:02d}:00"
    return None, None

def _normalize_payment_method(method: str | None, description: str) -> str:
    # Preserve underscores for exact canonical enum matching BEFORE text normalization.
    raw_exact = (method or "").strip().lower().replace("-", "_").replace(" ", "_")
    if raw_exact in _KNOWN_PAYMENT_METHODS and raw_exact != "unknown":
        return raw_exact
    combined = f"{normalize_text(method)} {normalize_text(description)}"
    if any(k in combined for k in ("geldautomat", "atm", "bargeldauszahlung", "cash withdrawal")):
        return "atm_cash"
    if any(k in combined for k in ("kartenzahlung", "abrechnung karte", "girocard", "debitkarte", "card payment", "pos")):
        return "card"
    if any(k in combined for k in ("lastschrift", "direct debit", "einzug")):
        return "direct_debit"
    if any(k in combined for k in ("ueberweisung", "sepa transfer", "bank transfer", "wire transfer")):
        return "sepa_transfer"
    if "bank booking" in combined or "db infoservices" in combined:
        return "bank_booking"
    return "unknown"

def compute_fingerprint(effective_date: str | None, amount: float, currency: str, direction: str, entity_key: str, ref_or_desc: str) -> str:
    payload = "|".join([effective_date or "", f"{round(amount, 2):.2f}", currency.upper(), direction, entity_key, ref_or_desc[:48]])
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]

def normalize_transaction(req: TransactionRequest) -> NormalizedTransaction:
    warnings: list[str] = []
    currency = req.currency.strip().upper()
    amount = round(float(req.amount), 2)
    for field_name, val in (
        ("counterparty_name", req.counterparty_name),
        ("counterparty_iban_masked", req.counterparty_iban_masked),
        ("description", req.description),
        ("payment_reference", req.payment_reference),
    ):
        if contains_unmasked_sensitive_data(val):
            warnings.append(f"SENSITIVE_INPUT_MASKED: Unmasked identifier detected in '{field_name}' and masked.")
    cp_masked = mask_sensitive_text(req.counterparty_name)
    desc_masked = mask_sensitive_text(req.description) or ""
    ref_masked = mask_sensitive_text(req.payment_reference) or ""
    iban_masked = mask_sensitive_text(req.counterparty_iban_masked)
    tx_date = _parse_date(req.transaction_date)
    if req.transaction_date and not tx_date:
        warnings.append(f"MALFORMED_DATE: Invalid transaction_date '{req.transaction_date}' ignored.")
    booking_date = _parse_date(req.booking_date)
    if req.booking_date and not booking_date:
        warnings.append(f"MALFORMED_DATE: Invalid booking_date '{req.booking_date}' ignored.")
    value_date = _parse_date(req.value_date)
    if req.value_date and not value_date:
        warnings.append(f"MALFORMED_DATE: Invalid value_date '{req.value_date}' ignored.")
    tx_time = _parse_time(req.transaction_time)
    if req.transaction_time and not tx_time:
        warnings.append(f"MALFORMED_TIME: Invalid transaction_time '{req.transaction_time}' ignored.")
    emb_date, emb_time = _extract_embedded_datetime(f"{desc_masked} {ref_masked}", anchor_date_iso=booking_date or value_date or tx_date)
    date_source = "missing"
    if tx_date:
        effective_date = tx_date
        date_source = "request_transaction_date"
        if emb_date and emb_date != tx_date:
            warnings.append(
                f"DATE_DISCREPANCY: Embedded description date '{emb_date}'"
                + (f" {emb_time}" if emb_time else "")
                + f" differs from supplied transaction_date '{tx_date}'."
            )
        elif tx_time is None and emb_date == tx_date and emb_time is not None:
            tx_time = emb_time
    elif emb_date:
        tx_date = emb_date
        effective_date = emb_date
        if tx_time is None:
            tx_time = emb_time
        date_source = "embedded_description_datetime" if tx_time else "embedded_description_date"
    elif booking_date:
        effective_date = booking_date
        date_source = "booking_date_fallback"
    elif value_date:
        effective_date = value_date
        date_source = "value_date_fallback"
    else:
        effective_date = None
        warnings.append("MISSING_DATE: No valid transaction, booking, or value date supplied.")
    cp_norm = normalize_text(cp_masked)
    desc_norm = normalize_text(desc_masked)
    ref_norm = normalize_text(ref_masked)
    pm = _normalize_payment_method(req.payment_method, desc_masked)
    fp = compute_fingerprint(effective_date, amount, currency, req.payment_direction, req.counterparty_iban_hash or cp_norm, ref_norm or desc_norm)
    return NormalizedTransaction(
        source_channel=req.source_channel, source_provider=req.source_provider.strip().lower(),
        source_record_id=req.source_record_id.strip(),
        source_message_id=req.source_message_id.strip() if req.source_message_id else None,
        payment_direction=req.payment_direction, amount=amount, currency=currency,
        transaction_date=tx_date, transaction_time=tx_time, booking_date=booking_date,
        value_date=value_date, effective_date=effective_date, date_source=date_source,
        embedded_timestamp_found=emb_date is not None,
        counterparty_raw_masked=cp_masked.strip() if cp_masked and cp_masked.strip() else None,
        counterparty_normalized=cp_norm, counterparty_iban_masked=iban_masked,
        counterparty_iban_hash=req.counterparty_iban_hash,
        counterparty_bic=req.counterparty_bic.strip().upper() if req.counterparty_bic else None,
        counterparty_bank_name=req.counterparty_bank_name.strip() if req.counterparty_bank_name else None,
        description_masked=desc_masked.strip(), description_normalized=desc_norm,
        payment_reference_masked=ref_masked.strip(), payment_reference_normalized=ref_norm,
        payment_method=pm, own_account_label=req.own_account_label.strip() if req.own_account_label else None,
        own_account_match_hint=req.own_account_match_hint, is_recurring_hint=req.is_recurring_hint,
        fingerprint=fp, warnings=warnings,
    )
