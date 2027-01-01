"""Shared definition of payments that count toward the food budget."""
from typing import Any

DEFAULT_WEEKLY_BUDGET = 30.0
DEFAULT_MONTHLY_BUDGET = 130.0
FOOD_BUDGET_CATEGORIES = {"groceries", "dining & coffee", "dining", "eating out", "food & dining"}


def is_food_category(category: Any) -> bool:
    return str(category or "").strip().lower() in FOOD_BUDGET_CATEGORIES


def _flag(value: Any) -> bool:
    return value in (True, 1, "1", "true")


def is_food_budget_tx(tx: dict[str, Any]) -> bool:
    if str(tx.get("review_status") or "") not in {"auto_categorized", "user_confirmed"}:
        return False
    if str(tx.get("flow_type") or "").lower() != "expense":
        return False
    if not is_food_category(tx.get("final_category")):
        return False
    if str(tx.get("payment_direction") or "debit").lower() == "credit":
        return False
    if any(_flag(tx.get(k)) for k in ("is_own_transfer", "is_income", "is_refund")):
        return False
    merchant = str(tx.get("extracted_merchant") or tx.get("counterparty_name") or "").strip()
    if str(tx.get("source_channel") or "") == "gmail" and not merchant and "db infoservices" in str(tx.get("description") or "").lower():
        return False
    return True


def food_budget_amount(tx: dict[str, Any]) -> float | None:
    currency = str(tx.get("currency") or "EUR").upper()
    if currency == "EUR":
        value = tx.get("amount") if tx.get("amount") is not None else tx.get("amount_base")
    else:
        value = tx.get("amount_base")
    if value is None:
        return None
    return abs(float(value or 0.0))
