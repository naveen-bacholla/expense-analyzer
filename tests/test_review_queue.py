"""Tests for the one-at-a-time review queue."""
from __future__ import annotations

import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.services.review_queue import ReviewQueueStore

HDR = {"X-API-Key": os.environ.get("ENGINE_API_KEY", "test-secret-key")}



@pytest.fixture(autouse=True)
def isolated_api_key(monkeypatch):
    # Set the key this module sends and restore any previous value afterwards.
    monkeypatch.setattr(app.state, "api_key", HDR["X-API-Key"])

def test_single_uncertain_shows_card_immediately(tmp_path: Path) -> None:
    q = ReviewQueueStore(tmp_path / "r.sqlite")
    r = q.enqueue([{"transaction_id": 1}], bulk=False)
    assert r["action"] == "card" and r["transaction_id"] == 1
    # another single arrival while a card is open waits
    r = q.enqueue([{"transaction_id": 2}], bulk=False)
    assert r["action"] == "none"
    nxt = q.resolve(1, "done")
    assert nxt["action"] == "card" and nxt["transaction_id"] == 2
    end = q.resolve(2, "skipped")
    assert end["action"] == "caught_up"
    assert q.status()["counts"].get("skipped") == 1


def test_bulk_sends_heads_up_then_one_by_one(tmp_path: Path) -> None:
    q = ReviewQueueStore(tmp_path / "r.sqlite")
    r = q.enqueue([{"transaction_id": i} for i in range(10, 22)], bulk=True)
    assert r["action"] == "heads_up" and r["waiting"] == 12
    # more arrive before start: no second heads-up
    assert q.enqueue([{"transaction_id": 30}], bulk=False)["action"] == "none"
    first = q.start()
    assert first["action"] == "card" and first["transaction_id"] == 10
    assert q.start()["action"] == "busy"
    seen = [first["transaction_id"]]
    cur = first
    while cur["action"] == "card":
        cur = q.resolve(cur["transaction_id"], "done")
        if cur["action"] == "card":
            seen.append(cur["transaction_id"])
    assert seen == list(range(10, 22)) + [30]
    assert cur["action"] == "caught_up"


def test_resolve_ignores_other_transactions(tmp_path: Path) -> None:
    q = ReviewQueueStore(tmp_path / "r.sqlite")
    q.enqueue([{"transaction_id": 1}])
    r = q.resolve(99, "done")
    assert r["action"] == "none" and q.status()["active_tx_id"] == 1


def test_duplicate_enqueue_ignored(tmp_path: Path) -> None:
    q = ReviewQueueStore(tmp_path / "r.sqlite")
    q.enqueue([{"transaction_id": 1}])
    q.resolve(1)
    r = q.enqueue([{"transaction_id": 1}])
    assert r["added"] == 0 and r["action"] == "none"


def test_requeue_skipped(tmp_path: Path) -> None:
    q = ReviewQueueStore(tmp_path / "r.sqlite")
    q.enqueue([{"transaction_id": 1}])
    q.resolve(1, "skipped")
    r = q.requeue_skipped()
    assert r["requeued"] == 1 and r["waiting"] == 1
    assert q.start()["transaction_id"] == 1


def test_review_api(tmp_path: Path) -> None:
    client = TestClient(app)
    assert client.post("/v1/app/review-queue/start").status_code in (401, 403)
    app.state.review_store = ReviewQueueStore(tmp_path / "api.sqlite")
    try:
        r = client.post("/v1/app/review-queue/enqueue", json={"items": [{"transaction_id": 5}], "bulk": False}, headers=HDR).json()
        assert r["action"] == "card"
        r = client.post("/v1/app/review-queue/resolve", json={"transaction_id": 5, "outcome": "done"}, headers=HDR).json()
        assert r["action"] == "caught_up"
    finally:
        app.state.review_store = None
