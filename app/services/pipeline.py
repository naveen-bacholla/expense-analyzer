"""End-to-end stateless transaction-intelligence pipeline orchestrator."""
from __future__ import annotations
from collections import Counter
from app.config import settings
from app.models.analysis import AnalysisResponse, BatchAnalysisResponse, GovernanceInfo, NormalizedSummary
from app.models.transaction import BatchAnalyzeRequest, DuplicateCandidate, TransactionRequest
from app.policies.safety import build_governance_metadata, mask_own_account_aliases
from app.policies.taxonomy import ClassificationStatus, EvidenceStrength, MerchantResolutionStatus, Recommendation, TransactionType
from app.models.analysis import EvidenceItem
from app.repositories.knowledge_repository import KnowledgeRepository
from app.services.category_classifier import classify_category
from app.services.confidence import assess_confidence
from app.services.duplicate_analyzer import analyze_duplicates
from app.services.explanation import build_recommendation_and_explanation
from app.services.merchant_resolver import resolve_processor_and_merchant
from app.services.normalizer import normalize_transaction
from app.services.transaction_type import classify_transaction_type

class TransactionIntelligencePipeline:
    def __init__(self, repository: KnowledgeRepository, learning_engine=None) -> None:
        self._repo = repository
        self._learning_engine = learning_engine

    def analyze_one(
        self,
        req: TransactionRequest,
        extra_candidates: list[DuplicateCandidate] | None = None,
    ) -> AnalysisResponse:
        # 1-2. Validation (already done by Pydantic) & Normalisation
        tx = normalize_transaction(req)
        evidence = []
        warnings = list(tx.warnings)

        # 3-4. Processor identification (separate from merchant) & Merchant resolution
        processor, merchant, merch_ev = resolve_processor_and_merchant(tx, self._repo)
        evidence.extend(merch_ev)

        # 5. Transaction-type classification
        tx_type, type_ev = classify_transaction_type(tx, processor, merchant, self._repo)
        evidence.extend(type_ev)

        # Pure non-merchant internal types mark merchant as not_applicable if unresolved
        if merchant.status == MerchantResolutionStatus.UNRESOLVED and not merchant.candidates and tx_type.transaction_type in {TransactionType.OWN_TRANSFER, TransactionType.BANK_FEE, TransactionType.CASH_WITHDRAWAL}:
            merchant = merchant.model_copy(update={"status": MerchantResolutionStatus.NOT_APPLICABLE})

        # 6. Expense-category classification (when applicable)
        classification, unverified_notes, cat_ev, cat_warnings = classify_category(tx, merchant, tx_type, self._repo)
        evidence.extend(cat_ev)
        warnings.extend(cat_warnings)


        # 5b. Consult verified deterministic LearningEngine rules on future incoming transactions
        # (never alters historical rows, never overrides conflicts or safety holds, zero AI auto-categorization)
        if self._learning_engine is not None and merchant.status == MerchantResolutionStatus.UNRESOLVED:
            lr_res = self._learning_engine.apply_verified_rules({
                "source_record_id": tx.source_record_id,
                "amount": tx.amount,
                "payment_direction": tx.payment_direction,
                "description": tx.description_masked,
                "counterparty_name": tx.counterparty_raw_masked,
                "engine_transaction_type": tx_type.transaction_type.value,
                "duplicate_status": "unique",
                "warnings": warnings,
            }, record_match=False)
            if lr_res.get("matched"):
                if lr_res.get("applied"):
                    lr_cat = lr_res.get("category")
                    lr_merch = lr_res.get("merchant")
                    lr_type = lr_res.get("transaction_type")
                    merchant = merchant.model_copy(update={
                        "status": MerchantResolutionStatus.RESOLVED_EXACT,
                        "display_name": lr_merch,
                        "normalized_name": lr_merch.lower() if lr_merch else None,
                        "resolution_method": f"learned_rule:{lr_res['rule_id']}:v{lr_res['rule_version']}",
                        "candidates": [lr_merch] if lr_merch else [],
                    })
                    if lr_cat:
                        classification = classification.model_copy(update={
                            "status": ClassificationStatus.CLASSIFIED,
                            "category": lr_cat,
                            "mapping_id": f"{lr_res['rule_id']}:v{lr_res['rule_version']}",
                            "reason": f"Applied verified human-confirmed rule '{lr_res['rule_id']}' (v{lr_res['rule_version']}, provenance={lr_res['source_transaction_id']}).",
                        })
                    if lr_type:
                        tx_type = tx_type.model_copy(update={"transaction_type": TransactionType(lr_type), "rule_id": f"learned:{lr_res['rule_id']}"})
                    evidence.append(EvidenceItem(
                        stage="verified_learning",
                        signal="learned_rule_applied",
                        detail=f"Matched verified rule {lr_res['rule_id']} v{lr_res['rule_version']} (source tx {lr_res['source_transaction_id']}).",
                        source=f"learned_rule:{lr_res['rule_id']}:v{lr_res['rule_version']}",
                        verified=True,
                    ))
                elif lr_res.get("reason") in ("conflicting_rules_active", "multiple_rules_disagree"):
                    merchant = merchant.model_copy(update={"status": MerchantResolutionStatus.AMBIGUOUS})
                    warnings.append(f"CONFLICTING_LEARNED_RULES: {lr_res.get('reason')} ({','.join(lr_res.get('candidate_rule_ids', []))}).")
                    evidence.append(EvidenceItem(
                        stage="verified_learning",
                        signal="learned_rule_conflict",
                        detail="Conflicting verified rules detected; held for human review.",
                        source="learning_engine",
                        verified=True,
                    ))

        # 7. Duplicate detection (stateless against supplied candidates)
        all_candidates = list(req.candidate_transactions)
        if extra_candidates:
            all_candidates.extend(extra_candidates)
        duplicate, dup_ev = analyze_duplicates(tx, merchant, all_candidates)
        evidence.extend(dup_ev)

        # 8. Explainable confidence assessment (nullable when uncalibrated)
        confidence = assess_confidence(merchant, tx_type, classification, duplicate, warnings, bool(unverified_notes))

        # 9. Evidence, warnings & recommendation generation
        own_aliases = self._repo.get_own_account_aliases()
        recommendation, explanation, safe_evidence, safe_warnings, governance = build_recommendation_and_explanation(
            processor, merchant, tx_type, classification, duplicate, confidence, evidence, warnings,
            own_account_aliases=own_aliases,
        )
        tx_type = tx_type.model_copy(update={"reason": mask_own_account_aliases(tx_type.reason, own_aliases) or ""})
        classification = classification.model_copy(update={"reason": mask_own_account_aliases(classification.reason, own_aliases) or ""})
        duplicate = duplicate.model_copy(update={"reason": mask_own_account_aliases(duplicate.reason, own_aliases) or ""})
        safe_desc_masked = mask_own_account_aliases(tx.description_masked, own_aliases) or ""

        # Record provenance match when verified rule actually survived duplicate & conflict checks
        if self._learning_engine is not None and duplicate.status.value == "unique" and recommendation == Recommendation.ACCEPT_SUGGESTION and str(merchant.resolution_method or "").startswith("learned_rule:"):
            self._learning_engine.apply_verified_rules({
                "source_record_id": tx.source_record_id,
                "amount": tx.amount,
                "payment_direction": tx.payment_direction,
                "description": tx.description_masked,
                "counterparty_name": tx.counterparty_raw_masked,
                "engine_transaction_type": tx_type.transaction_type.value,
                "duplicate_status": "unique",
                "warnings": warnings,
            }, record_match=True)

        norm_summary = NormalizedSummary(
            source_channel=tx.source_channel,
            source_provider=tx.source_provider,
            source_record_id=tx.source_record_id,
            payment_direction=tx.payment_direction,
            amount=tx.amount,
            currency=tx.currency,
            transaction_date=tx.transaction_date,
            transaction_time=tx.transaction_time,
            booking_date=tx.booking_date,
            value_date=tx.value_date,
            effective_date=tx.effective_date,
            date_source=tx.date_source,
            payment_method=tx.payment_method,
            counterparty_iban_masked=tx.counterparty_iban_masked,
            description_masked=safe_desc_masked,
        )

        return AnalysisResponse(
            schema_version=settings.schema_version,
            engine_version=settings.service_version,
            source_record_id=tx.source_record_id,
            normalized=norm_summary,
            processor=processor,
            merchant=merchant,
            transaction_type=tx_type,
            classification=classification,
            duplicate=duplicate,
            confidence=confidence,
            recommendation=recommendation,
            explanation=explanation,
            evidence=safe_evidence,
            warnings=safe_warnings,
            unverified_suggestions=unverified_notes,
            governance=governance,
        )

    def analyze_batch(self, batch: BatchAnalyzeRequest) -> BatchAnalysisResponse:
        results: list[AnalysisResponse] = []
        seen_candidates: list[DuplicateCandidate] = []
        for req in batch.transactions:
            res = self.analyze_one(req, extra_candidates=seen_candidates if batch.check_intra_batch_duplicates else None)
            results.append(res)
            if batch.check_intra_batch_duplicates:
                seen_candidates.append(DuplicateCandidate(
                    source_record_id=req.source_record_id,
                    source_channel=req.source_channel,
                    source_message_id=req.source_message_id,
                    payment_direction=req.payment_direction,
                    amount=req.amount,
                    currency=req.currency,
                    transaction_date=res.normalized.transaction_date,
                    transaction_time=res.normalized.transaction_time,
                    booking_date=res.normalized.booking_date,
                    counterparty_name=req.counterparty_name,
                    merchant_hint=res.merchant.display_name,
                    description=res.normalized.description_masked,
                    payment_reference=req.payment_reference,
                ))
        return BatchAnalysisResponse(
            schema_version=settings.schema_version,
            engine_version=settings.service_version,
            total_received=len(batch.transactions),
            total_analyzed=len(results),
            summary_by_recommendation=dict(sorted(Counter(r.recommendation.value for r in results).items())),
            summary_by_transaction_type=dict(sorted(Counter(r.transaction_type.transaction_type.value for r in results).items())),
            summary_by_duplicate_status=dict(sorted(Counter(r.duplicate.status.value for r in results).items())),
            results=results,
            governance=GovernanceInfo.model_validate(build_governance_metadata()),
        )
