"""Phase O (enhanced) — Independent live evidence collection & prioritized human review queue.

Maintains a strictly separate JSON dataset keyed by source_record_id:
- Engine predictions are stored under engine_snapshot (advisory reference only).
- Human-confirmed ground truth lives separately under human_ground_truth (defaults to unverified).
- Never modifies production transactions or historical Phase D/G/J/L results.
- Never stores unmasked IBANs, card numbers, API keys, or own-account aliases.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.policies.safety import mask_own_account_aliases, mask_sensitive_text
from app.policies.taxonomy import APPROVED_CATEGORY_SET, TransactionType

MON_DIR = ROOT / "monitoring"
CONFIG_PATH = MON_DIR / "monitoring_config.json"
EV_DIR = MON_DIR / "evidence"
DATASET_PATH = EV_DIR / "live_eval_dataset.json"
QUEUE_JSON_PATH = EV_DIR / "review_queue.json"
QUEUE_MD_PATH = EV_DIR / "review_queue.md"

VALID_VERIFICATION = frozenset({"unverified", "partially_verified", "verified"})
VALID_TX_TYPES = frozenset(t.value for t in TransactionType)
VALID_OUTCOMES = frozenset({
    "correct", "incorrect", "abstain_ok", "exclude_unsafe",
    "duplicate_correct", "duplicate_fp", "duplicate_fn",
})
HIGH_VALUE_EUR_THRESHOLD = 200.0
PRIORITY_RANK = {"critical": 0, "high": 1, "normal": 2}


def _load_kb_terms() -> tuple[list[str], list[str], str]:
    kb_path = ROOT / "knowledge" / "verified_knowledge.json"
    if not kb_path.is_file():
        return [], [], "missing"
    raw = kb_path.read_bytes()
    kb = json.loads(raw.decode("utf-8"))
    own_aliases = [a.strip() for a in kb.get("own_account_aliases", []) if a and len(a.strip()) >= 3]
    known_merchants = sorted({
        m.get("canonical_name", "").strip().lower()
        for m in kb.get("merchant_category_mappings", [])
        if m.get("canonical_name")
    })
    return own_aliases, known_merchants, hashlib.sha256(raw).hexdigest()


def _sanitize(text: str | None, own_aliases: list[str]) -> str:
    if not text:
        return ""
    s = mask_sensitive_text(str(text)) or ""
    s = mask_own_account_aliases(s, own_aliases) or ""
    return s.strip()


def _load_dataset(kb_sha: str) -> dict[str, Any]:
    if DATASET_PATH.is_file():
        return json.loads(DATASET_PATH.read_text(encoding="utf-8"))
    return {
        "dataset_id": "phase_o_live_independent_eval_v1",
        "created_at_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
        "frozen_kb_sha256_at_start": kb_sha,
        "records": {},
        "notes": "Strictly separated from production transactions and historical Phase D/G/J/L benchmarks. Engine predictions never populate human_ground_truth.",
    }


def _save_dataset(ds: dict[str, Any]) -> None:
    EV_DIR.mkdir(parents=True, exist_ok=True)
    ds["updated_at_utc"] = dt.datetime.now(dt.timezone.utc).isoformat()
    tmp = DATASET_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(ds, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(DATASET_PATH)


def _fetch_tx_amounts_ro(cfg: dict[str, Any]) -> dict[str, float]:
    db_path = cfg.get("sqlite_db_path")
    tx_table = cfg.get("transactions_table")
    if not db_path or not tx_table:
        return {}
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        rows = conn.execute(f"SELECT source_record_id, amount FROM {tx_table}").fetchall()
        return {str(r[0]): float(r[1]) for r in rows if r[1] is not None}
    finally:
        conn.close()


def _classify_priority_tags(rec: dict[str, Any], amount_eur: float | None) -> tuple[str, list[str]]:
    snap = rec["engine_snapshot"]
    gt = rec["human_ground_truth"]
    tags: list[str] = []

    if snap["processing_status"] != "completed":
        tags.append("engine_failure")
    expl_low = (snap.get("explanation") or "").lower()
    if "no usable description" in expl_low or "p2p_blank_description" in expl_low:
        tags.append("blank_sepa")
    if amount_eur is not None and abs(amount_eur) >= HIGH_VALUE_EUR_THRESHOLD:
        tags.append("high_value")
    if gt.get("confirmed_transaction_type") and gt["confirmed_transaction_type"] != snap["engine_transaction_type"]:
        tags.append("type_mismatch")
    if snap["duplicate_status"] in {"exact_duplicate", "probable_duplicate", "possible_cross_source_duplicate"}:
        tags.append("potential_duplicate")
    if rec.get("kb_novelty") == "unseen_merchant":
        tags.append("unseen_merchant")
    if snap.get("classification_status") in {"unclassified", "abstained"} or not snap.get("proposed_category"):
        tags.append("uncertain_category")
    if snap.get("recommendation") == "manual_review" or any(str(w).startswith("DATE_DISCREPANCY") for w in snap.get("warnings", [])):
        tags.append("manual_review_flag")

    if any(t in tags for t in ("engine_failure", "blank_sepa", "high_value", "type_mismatch")):
        priority = "critical"
    elif any(t in tags for t in ("potential_duplicate", "unseen_merchant", "manual_review_flag")):
        priority = "high"
    else:
        priority = "normal"
    return priority, tags


def _write_review_queue(ds: dict[str, Any], cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    amounts = _fetch_tx_amounts_ro(cfg) if cfg else {}
    queue_items = []
    for srid, rec in sorted(ds["records"].items()):
        gt = rec["human_ground_truth"]
        snap = rec["engine_snapshot"]
        if gt["verification_status"] == "verified":
            continue
        amt = amounts.get(srid)
        priority, tags = _classify_priority_tags(rec, amt)
        queue_items.append({
            "source_record_id": srid,
            "source_channel": rec["source_channel"],
            "analyzed_at": snap["analyzed_at"],
            "amount_eur": round(amt, 2) if amt is not None else None,
            "kb_novelty": rec["kb_novelty"],
            "priority": priority,
            "priority_tags": tags,
            "verification_status": gt["verification_status"],
            "predicted_merchant": snap["merchant_display_name"] or None,
            "predicted_category": snap["proposed_category"] or None,
            "predicted_type": snap["engine_transaction_type"],
            "predicted_duplicate": snap["duplicate_status"],
            "recommendation": snap["recommendation"],
            "warnings": snap["warnings"],
            "confirm_command_hint": (
                f"python monitoring/evidence_collector.py confirm --source-id '{srid}' "
                f"--type <type> --category <cat> --merchant <name> --dup <duplicate|unique> --verification verified"
            ),
        })

    queue_items.sort(key=lambda x: (PRIORITY_RANK.get(x["priority"], 9), -(x["amount_eur"] or 0.0), x["source_record_id"]))

    tag_counts: dict[str, int] = {}
    for it in queue_items:
        for t in it["priority_tags"]:
            tag_counts[t] = tag_counts.get(t, 0) + 1

    queue_obj = {
        "generated_at_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
        "high_value_threshold_eur": HIGH_VALUE_EUR_THRESHOLD,
        "total_live_records": len(ds["records"]),
        "pending_review_count": len(queue_items),
        "verified_count": sum(1 for r in ds["records"].values() if r["human_ground_truth"]["verification_status"] == "verified"),
        "priority_counts": {p: sum(1 for i in queue_items if i["priority"] == p) for p in ("critical", "high", "normal")},
        "tag_counts": tag_counts,
        "items": queue_items,
    }
    EV_DIR.mkdir(parents=True, exist_ok=True)
    tmp_q = QUEUE_JSON_PATH.with_suffix(".json.tmp")
    tmp_q.write_text(json.dumps(queue_obj, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp_q.replace(QUEUE_JSON_PATH)

    md_lines = [
        "# Phase O — Prioritized Live Shadow Review Queue (Anonymized)",
        "",
        f"- **Generated (UTC):** `{queue_obj['generated_at_utc']}`",
        f"- **Total live records:** `{queue_obj['total_live_records']}` | **Verified:** `{queue_obj['verified_count']}` | **Pending:** `{queue_obj['pending_review_count']}`",
        f"- **Priority counts:** `critical={queue_obj['priority_counts']['critical']}`, `high={queue_obj['priority_counts']['high']}`, `normal={queue_obj['priority_counts']['normal']}`",
        f"- **Tag counts:** `{json.dumps(tag_counts)}`",
        f"- **High-value threshold:** `>= €{HIGH_VALUE_EUR_THRESHOLD:.2f}`",
        "",
    ]
    if not queue_items:
        md_lines.append("_No unseen live transactions pending review yet._")
    else:
        md_lines.extend([
            "| Priority | Source ID | Amount | Tags | Pred Type | Pred Merchant | Pred Category | Recommendation | Status |",
            "|---|---|---:|---|---|---|---|---|---|",
        ])
        for it in queue_items:
            amt_s = f"€{it['amount_eur']:.2f}" if it["amount_eur"] is not None else "n/a"
            md_lines.append(
                f"| `{it['priority']}` | `{it['source_record_id']}` | `{amt_s}` | `{','.join(it['priority_tags'])}` | "
                f"`{it['predicted_type']}` | `{it['predicted_merchant'] or '-'}` | `{it['predicted_category'] or '-'}` | "
                f"`{it['recommendation']}` | `{it['verification_status']}` |"
            )
    QUEUE_MD_PATH.write_text("\n".join(md_lines) + "\n", encoding="utf-8")
    return queue_obj


def cmd_sync() -> None:
    cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    hist_statuses = set(cfg["historical_processing_statuses"])
    own_aliases, known_merchants, kb_sha = _load_kb_terms()
    ds = _load_dataset(kb_sha)

    conn = sqlite3.connect(f"file:{cfg['sqlite_db_path']}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        rows = [
            dict(r) for r in conn.execute(
                f"SELECT * FROM {cfg['shadow_table']} ORDER BY createdAt ASC, id ASC"
            ).fetchall()
            if str(r["processing_status"]) not in hist_statuses
        ]
    finally:
        conn.close()

    added = 0
    for r in rows:
        srid = str(r["source_record_id"])
        if srid in ds["records"]:
            continue
        merch_name = _sanitize(r.get("merchant_display_name"), own_aliases)
        is_known_kb = bool(merch_name and merch_name.lower() in known_merchants)
        try:
            warns = [_sanitize(w, own_aliases) for w in json.loads(r.get("warnings_json") or "[]")]
        except Exception:
            warns = []

        ds["records"][srid] = {
            "source_record_id": srid,
            "source_channel": str(r.get("source_channel") or ""),
            "ingested_at_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
            "kb_novelty": "known_kb_merchant" if is_known_kb else "unseen_merchant",
            "eligible_for_independent_accuracy": True,
            "eligible_for_unseen_merchant_accuracy": not is_known_kb,
            "engine_snapshot": {
                "analyzed_at": str(r.get("analyzed_at") or ""),
                "engine_version": str(r.get("engine_version") or ""),
                "processing_status": str(r.get("processing_status") or ""),
                "merchant_status": str(r.get("merchant_status") or ""),
                "merchant_display_name": merch_name,
                "processor_name": _sanitize(r.get("processor_name"), own_aliases),
                "engine_transaction_type": str(r.get("engine_transaction_type") or ""),
                "proposed_category": str(r.get("proposed_category") or ""),
                "classification_status": str(r.get("classification_status") or ""),
                "duplicate_status": str(r.get("duplicate_status") or ""),
                "evidence_strength": str(r.get("evidence_strength") or ""),
                "confidence_score": r.get("confidence_score"),
                "recommendation": str(r.get("recommendation") or ""),
                "warnings": warns,
                "explanation": _sanitize(r.get("explanation"), own_aliases),
                "error_detail": _sanitize(r.get("error_detail"), own_aliases),
            },
            "human_ground_truth": {
                "verification_status": "unverified",
                "confirmed_at_utc": None,
                "confirmed_merchant": None,
                "confirmed_category": None,
                "confirmed_transaction_type": None,
                "confirmed_duplicate": None,
                "review_outcome": None,
                "notes": None,
            },
        }
        added += 1

    _save_dataset(ds)
    q = _write_review_queue(ds, cfg)
    print(
        f"PHASE_O_SYNC: added={added} total_live={len(ds['records'])} "
        f"verified={q['verified_count']} pending={q['pending_review_count']} "
        f"critical={q['priority_counts']['critical']} high={q['priority_counts']['high']}"
    )


def cmd_confirm(args: argparse.Namespace) -> None:
    cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    own_aliases, _known_merchants, kb_sha = _load_kb_terms()
    ds = _load_dataset(kb_sha)
    srid = args.source_id.strip()
    if srid not in ds["records"]:
        raise SystemExit(f"ERROR: source_record_id '{srid}' not found in live_eval_dataset.json (run sync first).")
    if args.verification not in VALID_VERIFICATION:
        raise SystemExit(f"ERROR: invalid --verification '{args.verification}'")
    if args.category and args.category not in APPROVED_CATEGORY_SET:
        raise SystemExit(f"ERROR: category '{args.category}' is not in canonical 15 categories: {sorted(APPROVED_CATEGORY_SET)}")
    if args.type and args.type not in VALID_TX_TYPES:
        raise SystemExit(f"ERROR: invalid --type '{args.type}' (allowed: {sorted(VALID_TX_TYPES)})")
    if args.outcome and args.outcome not in VALID_OUTCOMES:
        raise SystemExit(f"ERROR: invalid --outcome '{args.outcome}' (allowed: {sorted(VALID_OUTCOMES)})")

    ds["records"][srid]["human_ground_truth"] = {
        "verification_status": args.verification,
        "confirmed_at_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
        "confirmed_merchant": _sanitize(args.merchant, own_aliases) if args.merchant else None,
        "confirmed_category": args.category or None,
        "confirmed_transaction_type": args.type or None,
        "confirmed_duplicate": args.dup or None,
        "review_outcome": args.outcome or None,
        "notes": _sanitize(args.notes, own_aliases) if args.notes else None,
    }
    _save_dataset(ds)
    q = _write_review_queue(ds, cfg)
    print(f"PHASE_O_CONFIRMED: srid={srid} status={args.verification} verified_total={q['verified_count']} pending={q['pending_review_count']}")


def main() -> None:
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("sync")
    c = sub.add_parser("confirm")
    c.add_argument("--source-id", required=True)
    c.add_argument("--merchant", default=None)
    c.add_argument("--category", default=None)
    c.add_argument("--type", default=None)
    c.add_argument("--dup", choices=["duplicate", "unique"], default=None)
    c.add_argument("--outcome", default=None)
    c.add_argument("--verification", default="verified")
    c.add_argument("--notes", default=None)
    sub.add_parser("show-queue")
    args = p.parse_args()
    if args.cmd == "sync":
        cmd_sync()
    elif args.cmd == "confirm":
        cmd_confirm(args)
    elif args.cmd == "show-queue":
        print(QUEUE_MD_PATH.read_text(encoding="utf-8") if QUEUE_MD_PATH.is_file() else "No queue generated yet.")


if __name__ == "__main__":
    main()
