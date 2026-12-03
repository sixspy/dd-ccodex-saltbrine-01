"""sb_f01_snap_cert_jia.py —— 甲口径失败测（先红后绿）。

场景编号 SLP-01：盐务巡检晨巡东门结晶廊，见封存拓印模糊（编号 saltbrine-01），
化验学徒欲借邻池批号重打，被喝止。主链路口径择【甲】并全程落地、不与乙混用：

    开证必须与「卤度封存齐备性 + 拓印/骑缝批号同窗核对」捆进同一个数据库事务；
    快照缺席、拓印缺失/模糊、批号不符、借邻池批号、窗口未核 —— 事务整段失败，
    sb_crystal_grade 正式结晶分级证表零增，issue_grade 审计同样零增（同事务回滚）。

本文件在产品代码未改时首跑必须见红：旧实现无视拓印/闸册，缺批照样绿灯出证。
"""
from __future__ import annotations

import pytest

from sb_f01_support import (
    build_gate_chain,
    cert_count_for_seal,
    ensure_writer,
    error_code,
    issue_audit_count,
    issue_cert,
    login,
    make_sealed_snapshot,
    total_cert_count,
)

GATE_BLOCK_CODES = {
    "SEAL_MISSING",
    "SEAL_NOT_SEALED",
    "RUBBING_MISSING",
    "RUBBING_BLURRED",
    "RUBBING_SEAL_MISMATCH",
    "GATE_WINDOW_MISSING",
    "GATE_WINDOW_MISMATCH",
    "GATE_WINDOW_NOT_VERIFIED",
    "GATE_WINDOW_NOT_MATCHED",
    "GATE_BATCH_MISSING",
    "GATE_BATCH_MISMATCH",
    "BATCH_POOL_MISMATCH",
    "GRADE_DUP",
    "GATE_RACE",
}


def test_slp01_missing_batch_green_light_is_reproduced_as_red(client):
    """SLP-01 缺批绿灯出证：无拓印/无同窗凭证的封存快照不得签发正式证。

    红阶段该断言直接打在既有 /api/crystal/issue 上：旧服务忽略新字段并返回 200。
    """
    c, store = client
    tok = login(c)
    snap = make_sealed_snapshot(c, tok, pool="ZF-SLP01", brix=19.4)
    sid = snap["seal_id"]

    before_rows = cert_count_for_seal(store, sid)
    before_audit = issue_audit_count(store)

    resp = issue_cert(c, tok, sid, rubbing_code="saltbrine-01")

    assert resp.status_code == 409, (
        f"SLP-01 缺批不得绿灯出证，实际 HTTP {resp.status_code}：{resp.text}"
    )
    assert error_code(resp) in GATE_BLOCK_CODES
    assert cert_count_for_seal(store, sid) == before_rows == 0
    assert issue_audit_count(store) == before_audit


def test_jia_missing_seal_snapshot_transaction_rolls_back_zero_rows(client):
    """快照缺席：事务整段失败，正式证表零增。"""
    c, store = client
    tok = login(c)
    total_before = total_cert_count(store)
    audit_before = issue_audit_count(store)

    resp = issue_cert(c, tok, 999999, rubbing_code="saltbrine-01", window_code="WIN-X")

    assert resp.status_code == 409
    assert error_code(resp) == "SEAL_MISSING"
    assert total_cert_count(store) == total_before
    assert issue_audit_count(store) == audit_before


def test_jia_void_seal_snapshot_blocks_issue(client):
    """快照已作废：同样不得开证且零增。"""
    c, store = client
    tok = login(c)
    snap = make_sealed_snapshot(c, tok, pool="ZF-JIA-VOID", brix=20.0)
    sid = snap["seal_id"]
    store.execute("UPDATE sb_brine_seal SET status='void' WHERE id=?", (sid,))

    resp = issue_cert(c, tok, sid)

    assert resp.status_code == 409
    assert error_code(resp) == "SEAL_NOT_SEALED"
    assert cert_count_for_seal(store, sid) == 0


def test_jia_sealed_but_no_rubbing_zero_formal_rows(client):
    """有封存快照、无东门廊拓印登记：甲事务回滚，正式证表零增。"""
    c, store = client
    tok = login(c)
    snap = make_sealed_snapshot(c, tok, pool="ZF-JIA-NORUB", brix=20.1)
    sid = snap["seal_id"]
    total_before = total_cert_count(store)

    resp = issue_cert(c, tok, sid)

    assert resp.status_code == 409
    assert error_code(resp) == "RUBBING_MISSING"
    assert cert_count_for_seal(store, sid) == 0
    assert total_cert_count(store) == total_before


def test_jia_blurred_rubbing_saltbrine01_blocks(client):
    """saltbrine-01 拓印模糊（种子晨巡场景 SEAL-SB01/WIN-SB01-0612）：
    铜锣响时核拓印，模糊不可核即缺，不出证且正式证表零增。"""
    c, store = client
    tok = login(c)
    seal = store.fetch_one("SELECT id FROM sb_brine_seal WHERE seal_code='SEAL-SB01'")
    assert seal is not None
    sid = seal["id"]
    assert cert_count_for_seal(store, sid) == 0

    resp = issue_cert(
        c,
        tok,
        sid,
        rubbing_code="saltbrine-01",
        window_code="WIN-SB01-0612",
    )

    assert resp.status_code == 409
    assert error_code(resp) == "RUBBING_BLURRED"
    assert cert_count_for_seal(store, sid) == 0


def test_jia_borrowed_neighbor_pool_batch_rejected_same_window(client):
    """学徒借邻池 ZF-B3 批号 + 硫酸纸蘸影：池属不一致，同窗核对与开证双拒。"""
    c, store = client
    tok = login(c)
    # 本快照属于东门池 ZF-JIA-BORROW
    snap = make_sealed_snapshot(c, tok, pool="ZF-JIA-BORROW", brix=20.3)
    sid = snap["seal_id"]
    # 邻池 ZF-B3（种子里 SEAL-DEMO01 所属池）的批号被借来登记到本快照拓印
    build_gate_chain(
        c,
        tok,
        rubbing_code="saltbrine-borrow",
        batch_no="PB-B3-NEIGHBOR-0001",
        pool="ZF-B3",  # 刻意与快照池不同
        seal_id=sid,
        window_code="WIN-BORROW-1",
        cross_batch_no="PB-B3-NEIGHBOR-0001",
        verify=False,
    )
    verify = c.post(
        "/api/gate/window/verify",
        headers={"X-Saltbrine-Token": tok},
        json={"window_code": "WIN-BORROW-1"},
    )
    assert verify.status_code == 409
    assert error_code(verify) == "BATCH_POOL_MISMATCH"

    resp = issue_cert(
        c,
        tok,
        sid,
        rubbing_code="saltbrine-borrow",
        window_code="WIN-BORROW-1",
    )
    assert resp.status_code == 409
    assert error_code(resp) in {"BATCH_POOL_MISMATCH", "GATE_WINDOW_NOT_MATCHED"}
    assert cert_count_for_seal(store, sid) == 0


def test_jia_cross_batch_mismatch_rejected_at_issue_transaction(client):
    """拓印批号与东门廊骑缝批号不一致：即使绕过核对，开证事务内复检仍整段回滚。"""
    c, store = client
    tok = login(c)
    snap = make_sealed_snapshot(c, tok, pool="ZF-JIA-MM", brix=20.0)
    sid = snap["seal_id"]
    chain = build_gate_chain(
        c,
        tok,
        rubbing_code="saltbrine-mm",
        batch_no="PB-TRUE-7788",
        cross_batch_no="PB-FORGE-9999",
        pool=snap["pool"],
        seal_id=sid,
        window_code="WIN-MM-1",
        verify=False,
    )
    verify = c.post(
        "/api/gate/window/verify",
        headers={"X-Saltbrine-Token": tok},
        json={"window_code": chain["window_code"]},
    )
    assert verify.status_code == 409
    assert error_code(verify) == "GATE_BATCH_MISMATCH"

    resp = issue_cert(
        c,
        tok,
        sid,
        rubbing_code=chain["rubbing_code"],
        window_code=chain["window_code"],
    )
    assert resp.status_code == 409
    assert error_code(resp) in {"GATE_BATCH_MISMATCH", "GATE_WINDOW_NOT_MATCHED"}
    assert cert_count_for_seal(store, sid) == 0


def test_jia_window_not_verified_blocks_issue(client):
    """齐套登记但未做同窗核对：正式证不得签发。"""
    c, store = client
    tok = login(c)
    snap = make_sealed_snapshot(c, tok, pool="ZF-JIA-OPEN", brix=20.5)
    sid = snap["seal_id"]
    chain = build_gate_chain(
        c,
        tok,
        rubbing_code="saltbrine-open",
        batch_no="PB-OPEN-1",
        pool=snap["pool"],
        seal_id=sid,
        window_code="WIN-OPEN-1",
        verify=False,
    )
    resp = issue_cert(
        c,
        tok,
        sid,
        rubbing_code=chain["rubbing_code"],
        window_code=chain["window_code"],
    )
    assert resp.status_code == 409
    assert error_code(resp) == "GATE_WINDOW_NOT_VERIFIED"
    assert cert_count_for_seal(store, sid) == 0


def test_jia_window_rubbing_cross_mismatch_blocks(client):
    """窗口凭证属于另一张拓印：不得张冠李戴（同窗必须同一张拓印）。"""
    c, store = client
    tok = login(c)
    snap = make_sealed_snapshot(c, tok, pool="ZF-JIA-CROSS", brix=19.8)
    sid = snap["seal_id"]
    build_gate_chain(
        c, tok,
        rubbing_code="saltbrine-a", batch_no="PB-A-1", pool=snap["pool"],
        seal_id=sid, window_code="WIN-A-1",
    )
    build_gate_chain(
        c, tok,
        rubbing_code="saltbrine-b", batch_no="PB-B-1", pool=snap["pool"],
        seal_id=sid, window_code="WIN-B-1",
    )
    resp = issue_cert(
        c, tok, sid,
        rubbing_code="saltbrine-a",
        window_code="WIN-B-1",  # 窗口是 b 的
    )
    assert resp.status_code == 409
    assert error_code(resp) == "GATE_WINDOW_MISMATCH"
    assert cert_count_for_seal(store, sid) == 0


def test_jia_complete_gate_chain_atomic_issue_writes_cert_and_audit(client):
    """齐套（清晰拓印 + 同窗核对 matched + 骑缝批号一致 + 同池）后，同一事务原子开证。"""
    c, store = client
    tok = login(c)
    ensure_writer(store, "apprentice", "化验学徒·小砧")
    apprentice_token = login(c, username="apprentice")
    snap = make_sealed_snapshot(c, apprentice_token, pool="ZF-JIA-OK", brix=20.8)
    sid = snap["seal_id"]
    chain = build_gate_chain(
        c,
        apprentice_token,
        rubbing_code="saltbrine-jia-ok",
        batch_no="PB-JIAOK-20261203",
        pool=snap["pool"],
        seal_id=sid,
        window_code="WIN-JIA-OK",
    )

    total_before = total_cert_count(store)
    audit_before = issue_audit_count(store)
    resp = issue_cert(
        c,
        apprentice_token,
        sid,
        rubbing_code=chain["rubbing_code"],
        window_code=chain["window_code"],
        grade_class="优级",
        net_ton=15.0,
        moisture_pct=0.18,
    )
    assert resp.status_code == 200, f"齐套应放行: {resp.status_code} {resp.text}"
    cert = resp.json()["item"]
    assert cert["qualified"] == 1 and cert["voided"] == 0
    assert cert["brine_seal_id"] == sid
    assert cert_count_for_seal(store, sid) == 1
    assert total_cert_count(store) == total_before + 1
    assert issue_audit_count(store) == audit_before + 1

    window = c.get(
        "/api/gate/state",
        headers={"X-Saltbrine-Token": tok},
        params={"window_code": chain["window_code"]},
    ).json()["item"]
    assert window["window"]["status"] == "verified"
    assert window["window"]["match_result"] == "matched"
    assert window["ready"] is True


def test_jia_seal_service_must_not_report_saltbrine01_false_green(client):
    """盯卤度封存服务第一层假绿：SEAL-SB01/saltbrine-01 模糊态不得报 gate_ready=True。"""
    c, store = client
    tok = login(c)

    from backend.brine_seal_flow import BrineSealFlow

    rows = BrineSealFlow(store).list_seals()
    sb01 = next((r for r in rows if r.get("seal_code") == "SEAL-SB01"), None)
    assert sb01 is not None, "种子应含东门廊 saltbrine-01 封存快照 SEAL-SB01"
    assert sb01["rubbing_code"] == "saltbrine-01"
    assert sb01["imprint_state"] == "blurred"
    assert sb01.get("gate_ready") is False
    assert sb01.get("gate_state") == "rubbing_blurred"

    api_rows = c.get("/api/seal/list", headers={"X-Saltbrine-Token": tok}).json()["items"]
    api_sb01 = next(r for r in api_rows if r["seal_code"] == "SEAL-SB01")
    assert api_sb01.get("gate_ready") is False
    assert api_sb01.get("gate_state") == "rubbing_blurred"

    state = c.get(
        "/api/gate/state",
        headers={"X-Saltbrine-Token": tok},
        params={"rubbing_code": "saltbrine-01"},
    )
    assert state.status_code == 200
    item = state.json()["item"]
    assert item["ready"] is False
    assert item["gate_state"] == "rubbing_blurred"
