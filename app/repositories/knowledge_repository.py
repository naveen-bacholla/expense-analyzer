"""Isolated knowledge repository interfaces with in-memory/fixture-backed implementation.
Zero connections to production Data Tables (category_rules, known_counterparties, merchant_research).
"""
from __future__ import annotations
import json
from abc import ABC, abstractmethod
from pathlib import Path
from app.models.knowledge import (
    MerchantAlias, MerchantCategoryMapping, ProcessorRelationship,
    TransactionTypeMapping, UnverifiedAISuggestion,
)
from app.policies.taxonomy import TransactionType

class KnowledgeRepository(ABC):
    @abstractmethod
    def get_merchant_aliases(self) -> list[MerchantAlias]: ...
    @abstractmethod
    def get_verified_category_mappings(self) -> list[MerchantCategoryMapping]: ...
    @abstractmethod
    def get_transaction_type_mappings(self) -> list[TransactionTypeMapping]: ...
    @abstractmethod
    def get_processor_relationships(self) -> list[ProcessorRelationship]: ...
    @abstractmethod
    def get_unverified_ai_suggestions(self, merchant_key: str | None = None) -> list[UnverifiedAISuggestion]: ...
    @abstractmethod
    def get_own_account_aliases(self) -> list[str]: ...

class InMemoryKnowledgeRepository(KnowledgeRepository):
    def __init__(
        self,
        aliases: list[MerchantAlias] | None = None,
        category_mappings: list[MerchantCategoryMapping] | None = None,
        type_mappings: list[TransactionTypeMapping] | None = None,
        processors: list[ProcessorRelationship] | None = None,
        unverified_suggestions: list[UnverifiedAISuggestion] | None = None,
        own_account_aliases: list[str] | None = None,
    ) -> None:
        self._aliases = list(aliases or [])
        self._category_mappings = list(category_mappings or [])
        self._type_mappings = list(type_mappings or [])
        self._processors = list(processors or [])
        self._unverified_suggestions = list(unverified_suggestions or [])
        self._own_account_aliases = list(own_account_aliases or [])

    def get_merchant_aliases(self) -> list[MerchantAlias]:
        return [a for a in self._aliases if a.verified]

    def get_verified_category_mappings(self) -> list[MerchantCategoryMapping]:
        return [m for m in self._category_mappings if m.verified]

    def get_transaction_type_mappings(self) -> list[TransactionTypeMapping]:
        return sorted([m for m in self._type_mappings if m.verified], key=lambda m: m.priority, reverse=True)

    def get_processor_relationships(self) -> list[ProcessorRelationship]:
        return [p for p in self._processors if p.verified]

    def get_unverified_ai_suggestions(self, merchant_key: str | None = None) -> list[UnverifiedAISuggestion]:
        if merchant_key is None:
            return list(self._unverified_suggestions)
        key_l = merchant_key.strip().lower()
        if not key_l:
            return []
        return [
            s for s in self._unverified_suggestions
            if (sk := s.merchant_key.strip().lower()) and (sk == key_l or sk in key_l or key_l in sk)
        ]

    def get_own_account_aliases(self) -> list[str]:
        return list(self._own_account_aliases)

    @classmethod
    def from_json_file(cls, path: Path) -> InMemoryKnowledgeRepository:
        data = json.loads(path.read_text(encoding="utf-8"))
        return cls(
            aliases=[MerchantAlias.model_validate(x) for x in data.get("merchant_aliases", [])],
            category_mappings=[MerchantCategoryMapping.model_validate(x) for x in data.get("merchant_category_mappings", [])],
            type_mappings=[TransactionTypeMapping.model_validate(x) for x in data.get("transaction_type_mappings", [])],
            processors=[ProcessorRelationship.model_validate(x) for x in data.get("processor_relationships", [])],
            unverified_suggestions=[UnverifiedAISuggestion.model_validate(x) for x in data.get("unverified_ai_suggestions", [])],
            own_account_aliases=list(data.get("own_account_aliases", [])),
        )

def build_default_synthetic_repository() -> InMemoryKnowledgeRepository:
    return InMemoryKnowledgeRepository(
        aliases=[
            MerchantAlias(alias_id="al-001", canonical_merchant_id="m-freshmart", canonical_name="FreshMart", alias_pattern="freshmart"),
            MerchantAlias(alias_id="al-002", canonical_merchant_id="m-freshmart", canonical_name="FreshMart", alias_pattern="fresh mart"),
            MerchantAlias(alias_id="al-003", canonical_merchant_id="m-nordgrocer", canonical_name="NordGrocer", alias_pattern="nordgrocer"),
            MerchantAlias(alias_id="al-004", canonical_merchant_id="m-nordgrocer", canonical_name="NordGrocer", alias_pattern="n-grocer"),
            MerchantAlias(alias_id="al-005", canonical_merchant_id="m-cafebeispiel", canonical_name="Cafe Beispiel", alias_pattern="cafe beispiel"),
            MerchantAlias(alias_id="al-006", canonical_merchant_id="m-scootygo", canonical_name="ScootyGo Mobility", alias_pattern="scootygo"),
            MerchantAlias(alias_id="al-007", canonical_merchant_id="m-scootygo", canonical_name="ScootyGo Mobility", alias_pattern="scooty tech"),
            MerchantAlias(alias_id="al-008", canonical_merchant_id="m-citynet", canonical_name="CityNet Telecom", alias_pattern="citynet"),
            MerchantAlias(alias_id="al-009", canonical_merchant_id="m-fitclub", canonical_name="FitClub Sample", alias_pattern="fitclub"),
            MerchantAlias(alias_id="al-010", canonical_merchant_id="m-cloudnote", canonical_name="CloudNote SaaS", alias_pattern="cloudnote"),
            MerchantAlias(alias_id="al-011", canonical_merchant_id="m-carepharm", canonical_name="CarePharm Drugstore", alias_pattern="carepharm"),
            MerchantAlias(alias_id="al-012", canonical_merchant_id="m-railpass", canonical_name="SampleRail Express", alias_pattern="samplerail"),
            MerchantAlias(alias_id="al-013", canonical_merchant_id="m-bistroluxe", canonical_name="BistroLuxe", alias_pattern="bistroluxe"),
        ],
        category_mappings=[
            MerchantCategoryMapping(mapping_id="cm-001", canonical_merchant_id="m-freshmart", canonical_name="FreshMart", category="Groceries", default_purpose="Supermarket groceries"),
            MerchantCategoryMapping(mapping_id="cm-002", canonical_merchant_id="m-nordgrocer", canonical_name="NordGrocer", category="Groceries", default_purpose="Grocery purchase"),
            MerchantCategoryMapping(mapping_id="cm-003", canonical_merchant_id="m-cafebeispiel", canonical_name="Cafe Beispiel", category="Dining & Coffee", default_purpose="Cafe / coffee"),
            MerchantCategoryMapping(mapping_id="cm-004", canonical_merchant_id="m-scootygo", canonical_name="ScootyGo Mobility", category="Transport", default_purpose="Shared micro-mobility ride"),
            MerchantCategoryMapping(mapping_id="cm-005", canonical_merchant_id="m-citynet", canonical_name="CityNet Telecom", category="Utilities", default_purpose="Internet / telecom bill"),
            MerchantCategoryMapping(mapping_id="cm-006", canonical_merchant_id="m-fitclub", canonical_name="FitClub Sample", category="Health", default_purpose="Gym / fitness membership"),
            MerchantCategoryMapping(mapping_id="cm-007", canonical_merchant_id="m-cloudnote", canonical_name="CloudNote SaaS", category="Subscriptions", default_purpose="Digital software subscription"),
            MerchantCategoryMapping(mapping_id="cm-008", canonical_merchant_id="m-carepharm", canonical_name="CarePharm Drugstore", category="Personal Care", default_purpose="Drugstore / personal care"),
            MerchantCategoryMapping(mapping_id="cm-009", canonical_merchant_id="m-railpass", canonical_name="SampleRail Express", category="Transport", default_purpose="Rail travel ticket"),
            MerchantCategoryMapping(mapping_id="cm-010", canonical_merchant_id="m-bistroluxe", canonical_name="BistroLuxe", category="Dining & Coffee", default_purpose="Restaurant meal"),
        ],
        type_mappings=[
            TransactionTypeMapping(mapping_id="tm-001", name="Explicit Reversal / Chargeback", pattern=r"\b(storno|stornierung|rueckbuchung|rückbuchung|reversal|chargeback|zurueckgegeben|zurückgegeben|ruecklastschrift|rücklastschrift)\b", direction_filter="any", transaction_type=TransactionType.REVERSAL, default_purpose="Payment reversal / chargeback", priority=100),
            TransactionTypeMapping(mapping_id="tm-002", name="Explicit Refund / Return", pattern=r"\b(refund|erstattung|rueckerstattung|rückerstattung|retoure|reimbursement|kaufpreis\s+erstattet)\b", direction_filter="credit", transaction_type=TransactionType.REFUND, default_purpose="Merchant refund", priority=95),
            TransactionTypeMapping(mapping_id="tm-003", name="ATM Cash Withdrawal", pattern=r"\b(atm|geldautomat|bargeldauszahlung|cash\s+withdrawal|abhebung)\b", direction_filter="debit", transaction_type=TransactionType.CASH_WITHDRAWAL, default_purpose="ATM cash withdrawal (purpose unknown)", priority=92),
            TransactionTypeMapping(mapping_id="tm-004", name="Bank Fees & Charges", pattern=r"\b(kontofuehrung|kontoführung|entgeltabrechnung|kontoabschluss|abschlussposten|bank\s+fee|service\s+fee|kartenentgelt|jahresgebuehr|jahresgebühr|berechtigte\s+ablehnung)\b", direction_filter="debit", transaction_type=TransactionType.BANK_FEE, default_purpose="Bank account / service fee", priority=90),
            TransactionTypeMapping(mapping_id="tm-005", name="Salary & Income", pattern=r"\b(gehalt|lohn|salary|payroll|bezuege|bezüge|stipendium|scholarship|dividend|zinsen|interest\s+credit|vergütung|verguetung)\b", direction_filter="credit", transaction_type=TransactionType.INCOME, default_purpose="Salary / regular income", priority=88),
        ],
        processors=[
            ProcessorRelationship(
                processor_id="proc-payone", processor_name="PAYONE GmbH",
                descriptor_patterns=[r"\bpayone\b"],
                extraction_patterns=[
                    r"^([A-Za-z0-9ÄÖÜäöüß&.\- ]{2,40}?)\s+dankt\s+f(?:ü|ue)r\s+deinen\s+einkauf",
                    r"bluecode\s+id\s+[A-Z0-9]+\s+([A-Za-z0-9ÄÖÜäöüß&.\- ]{2,40})",
                ],
            ),
            ProcessorRelationship(
                processor_id="proc-paypal", processor_name="PayPal",
                descriptor_patterns=[r"\bpaypal\b"],
                extraction_patterns=[r"paypal\s*[.*\s]+([A-Za-z0-9ÄÖÜäöüß&.\- ]{2,40}?)(?://|/|$)"],
            ),
            ProcessorRelationship(
                processor_id="proc-sumup", processor_name="SumUp",
                descriptor_patterns=[r"\bsumup\b"],
                extraction_patterns=[r"sumup\s*[.*\s]+([A-Za-z0-9ÄÖÜäöüß&.\- ]{2,40}?)(?://|/|$)"],
            ),
            ProcessorRelationship(
                processor_id="proc-stripe", processor_name="Stripe",
                descriptor_patterns=[r"\bstripe\b"],
                extraction_patterns=[r"stripe\s*[.*\s]+([A-Za-z0-9ÄÖÜäöüß&.\- ]{2,40}?)(?://|/|$)"],
            ),
            ProcessorRelationship(
                processor_id="proc-adyen", processor_name="Adyen",
                descriptor_patterns=[r"\badyen\b"],
                extraction_patterns=[r"adyen\s*[.*\s]+([A-Za-z0-9ÄÖÜäöüß&.\- ]{2,40}?)(?://|/|$)"],
            ),
            ProcessorRelationship(
                processor_id="proc-klarna", processor_name="Klarna",
                descriptor_patterns=[r"\bklarna\b"],
                extraction_patterns=[r"klarna\s*[.*\s]+([A-Za-z0-9ÄÖÜäöüß&.\- ]{2,40}?)(?://|/|$)"],
            ),
            ProcessorRelationship(
                processor_id="proc-mollie", processor_name="Mollie",
                descriptor_patterns=[r"\bmollie\b"],
                extraction_patterns=[r"mollie\s*[.*\s]+([A-Za-z0-9ÄÖÜäöüß&.\- ]{2,40}?)(?://|/|$)"],
            ),
            ProcessorRelationship(
                processor_id="proc-finion", processor_name="Finion Capital GmbH",
                descriptor_patterns=[r"\bfinion\s+capital\b"],
                extraction_patterns=[r"(?:einzug\s+f(?:ü|ue)r|im\s+auftrag\s+von)\s+([^/|;]{3,50})"],
                is_collection_agency=True,
            ),
            ProcessorRelationship(
                processor_id="proc-remitflow", processor_name="RemitFlow",
                descriptor_patterns=[r"\bremitflow\b"],
                extraction_patterns=[],
                is_remittance_service=True,
            ),
        ],
        unverified_suggestions=[
            UnverifiedAISuggestion(
                suggestion_id="ai-unv-001", merchant_key="mysteryshop",
                suggested_merchant_name="MysteryShop GmbH", suggested_category="Shopping",
                suggested_transaction_type=TransactionType.EXPENSE,
                rationale="Unverified prototype fixture suggestion — must NOT auto-classify.",
            ),
        ],
        own_account_aliases=["own savings account", "demo owner", "sample own konto"],
    )
