"""Tests for split payments with friends (friends, splits, sessions, own-share accounting)."""
from __future__ import annotations

import os
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.services.split_store import SplitError, SplitStore, apply_own_shares

HDR = {"X-API-Key": os.environ.get("ENGINE_API_KEY", "test-secret-key")}



@pytest.fixture(autouse=True)
def isolated_api_key(monkeypatch):
    # Set the key this module sends and restore any previous value afterwards.
    monkeypatch.setattr(app.state, "api_key", HDR["X-API-Key"])

def test_tables_created(tmp_path: Path) -> None:
    db = tmp_path / "s.sqlite"
    SplitStore(db)
    names = {r[0] for r in sqlite3.connect(str(db)).execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"split_friends", "splits", "split_sessions"} <= names


def test_add_friend_is_case_insensitive_unique(tmp_path: Path) -> None:
    st = SplitStore(tmp_path / "s.sqlite")
    a = st.add_friend("  Ali ")
    b = st.add_friend("ali")
    assert a["created"] is True and b["created"] is False
    assert a["friend_id"] == b["friend_id"]
    assert [f["name"] for f in st.list_friends()] == ["Ali"]
    with pytest.raises(SplitError):
        st.add_friend("   ")
    with pytest.raises(SplitError):
        st.add_friend("/split")


def test_equal_split_two_ways_and_rounding(tmp_path: Path) -> None:
    st = SplitStore(tmp_path / "s.sqlite")
    ali = st.add_friend("Ali")["friend_id"]
    sara = st.add_friend("Sara")["friend_id"]
    r = st.save_split(10, 16.00, "equal", [ali])
    assert r["ways"] == 2 and r["own_share"] == 8.0 and r["shares"][0]["amount"] == 8.0
    r = st.save_split(11, 10.00, "equal", [ali, sara])
    assert r["ways"] == 3
    assert [s["amount"] for s in r["shares"]] == [3.33, 3.33]
    assert r["own_share"] == 3.34  # remainder cent stays with the owner
    assert round(r["own_share"] + sum(s["amount"] for s in r["shares"]), 2) == 10.00


def test_custom_split_and_validation(tmp_path: Path) -> None:
    st = SplitStore(tmp_path / "s.sqlite")
    ali = st.add_friend("Ali")["friend_id"]
    sara = st.add_friend("Sara")["friend_id"]
    r = st.save_split(20, 20.0, "custom", shares=[{"friend_id": ali, "amount": 8}, {"friend_id": sara, "amount": "5,50".replace(",", ".")}])
    assert r["own_share"] == 6.5
    with pytest.raises(SplitError):
        st.save_split(21, 10.0, "custom", shares=[{"friend_id": ali, "amount": 8}, {"friend_id": sara, "amount": 5}])
    with pytest.raises(SplitError):
        st.save_split(22, 10.0, "equal", [999])
    with pytest.raises(SplitError):
        st.save_split(23, 10.0, "equal", [])


def test_resplit_replaces_previous_and_remove(tmp_path: Path) -> None:
    st = SplitStore(tmp_path / "s.sqlite")
    ali = st.add_friend("Ali")["friend_id"]
    sara = st.add_friend("Sara")["friend_id"]
    st.save_split(30, 12.0, "equal", [ali])
    st.save_split(30, 12.0, "equal", [sara])
    g = st.get_split(30)
    assert [s["name"] for s in g["shares"]] == ["Sara"]
    assert st.remove_split(30) == 1
    assert st.get_split(30) is None


def test_settle_friend_or_item_keeps_own_share(tmp_path: Path) -> None:
    st = SplitStore(tmp_path / "s.sqlite")
    ali = st.add_friend("Ali")["friend_id"]
    st.save_split(40, 16.0, "equal", [ali])
    st.save_split(41, 9.0, "equal", [ali])
    snap = st.snapshot()
    items = [i for i in snap["items"] if i["friend_id"] == ali]
    assert st.settle(ali, items[0]["split_id"]) == 1
    snap = st.snapshot()
    assert sorted(i["status"] for i in snap["items"]) == ["open", "settled"]
    assert st.settle(ali) == 1
    assert all(i["status"] == "settled" for i in st.snapshot()["items"])
    # settled shares still reduce the owner's counted share
    assert st.snapshot()["shares"]["40"]["own_share"] == 8.0
    assert st.settle(ali, undo=True) == 2


def test_sessions(tmp_path: Path) -> None:
    st = SplitStore(tmp_path / "s.sqlite")
    assert st.snapshot("123")["session"] is None
    st.set_session("123", {"step": "await_name", "tx_id": 5})
    assert st.snapshot("123")["session"] == {"step": "await_name", "tx_id": 5}
    st.set_session("123", None)
    assert st.snapshot("123")["session"] is None


def test_apply_own_shares_only_changes_split_expenses() -> None:
    txs = [
        {"id": 1, "flow_type": "expense", "amount": 16.0, "amount_base": 16.0},
        {"id": 2, "flow_type": "expense", "amount": 5.0, "amount_base": 5.0},
        {"id": 3, "flow_type": "income", "amount": 16.0, "amount_base": 16.0},
    ]
    out = apply_own_shares(txs, {"1": {"own_share": 8.0, "full_amount": 16.0}, "3": {"own_share": 8.0, "full_amount": 16.0}})
    assert out[0]["amount_base"] == 8.0 and out[0]["full_amount_base"] == 16.0
    assert out[1]["amount_base"] == 5.0
    assert out[2]["amount_base"] == 16.0
    assert txs[0]["amount_base"] == 16.0  # input not mutated


def test_api_requires_key_and_roundtrip(tmp_path: Path) -> None:
    client = TestClient(app)
    assert client.post("/v1/app/splits/snapshot", json={}).status_code in (401, 403)
    app.state.split_store = SplitStore(tmp_path / "api.sqlite")
    try:
        r = client.post("/v1/app/splits/friends", json={"name": "Ali"}, headers=HDR)
        assert r.status_code == 200, r.text
        fid = r.json()["friend_id"]
        r = client.post("/v1/app/splits/save", json={"transaction_id": 77, "full_amount": 16.0, "mode": "equal", "friend_ids": [fid]}, headers=HDR)
        assert r.status_code == 200, r.text
        assert r.json()["own_share"] == 8.0
        r = client.post("/v1/app/splits/save", json={"transaction_id": 78, "full_amount": 10.0, "mode": "custom", "shares": [{"friend_id": fid, "amount": 11}]}, headers=HDR)
        assert r.status_code == 422
        snap = client.post("/v1/app/splits/snapshot", json={"chat_id": "1"}, headers=HDR).json()
        assert snap["shares"]["77"]["own_share"] == 8.0
        assert client.post("/v1/app/splits/settle", json={"friend_id": fid}, headers=HDR).json()["updated"] == 1
        assert client.post("/v1/app/splits/session", json={"chat_id": "1", "state": {"step": "x"}}, headers=HDR).status_code == 200
        assert client.post("/v1/app/splits/snapshot", json={"chat_id": "1"}, headers=HDR).json()["session"] == {"step": "x"}
    finally:
        app.state.split_store = None


def test_api_act_batch_and_errors(tmp_path: Path) -> None:
    client = TestClient(app)
    app.state.split_store = SplitStore(tmp_path / "act.sqlite")
    try:
        r = client.post("/v1/app/splits/act", json={"chat_id": "9", "ops": [
            {"op": "add_friend", "name": "Ali"}, {"op": "session", "state": {"step": "pick", "tx_id": 5}}]}, headers=HDR).json()
        assert r["ok"] is True
        fid = r["results"][0]["friend_id"]
        assert r["session"]["tx_id"] == 5
        r = client.post("/v1/app/splits/act", json={"chat_id": "9", "ops": [
            {"op": "save", "transaction_id": 5, "full_amount": 16, "mode": "equal", "friend_ids": [fid]},
            {"op": "session", "state": None}]}, headers=HDR).json()
        assert r["ok"] is True and r["shares"]["5"]["own_share"] == 8.0 and r["session"] is None
        r = client.post("/v1/app/splits/act", json={"ops": [{"op": "save", "transaction_id": 6, "full_amount": 5, "mode": "custom",
                                                          "shares": [{"friend_id": fid, "amount": 9}]}]}, headers=HDR).json()
        assert r["ok"] is False and "more than" in r["error"]
    finally:
        app.state.split_store = None
