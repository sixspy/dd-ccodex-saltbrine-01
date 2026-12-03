"""sb_f01_gate_race.py —— 证闸争用失败测（先红后绿）。

断言：证闸面对【两个会话令牌】并发双请求对打同一齐套快照时，
不得出现「无锁双成」—— 恰好一个请求 200 出证，其余 409，
sb_crystal_grade 中该快照的未作废正式证恒为 1 行。

红阶段证据（改动前实测）：8 会话屏障并发打同一快照，旧实现
check-then-insert 跨独立事务、无部分唯一约束，曾出现 6/8 甚至 8/8 全部成证。
甲口径落地后：开证全检查+插入+审计在同一 store 事务内持 RLock 串行，
并以 sb_crystal_grade(brine_seal_id) WHERE voided=0 部分唯一索引兜底跨进程争用。
"""
from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor

from sb_f01_support import (
    auth_headers,
    build_gate_chain,
    cert_count_for_seal,
    ensure_writer,
    login,
    make_sealed_snapshot,
)


def _ready_chain(client, token, tag: str):
    snap = make_sealed_snapshot(client, token, pool=f"ZF-RACE-{tag}", brix=21.0)
    chain = build_gate_chain(
        client,
        token,
        rubbing_code=f"saltbrine-race-{tag}",
        batch_no=f"PB-RACE-{tag}-BATCH",
        pool=snap["pool"],
        seal_id=snap["seal_id"],
        window_code=f"WIN-RACE-{tag}",
    )
    return snap, chain


def _fire(client, token, sid, chain, barrier, outcomes, lock):
    barrier.wait()
    resp = client.post(
        "/api/crystal/issue",
        headers=auth_headers(token),
        json={
            "brine_seal_id": sid,
            "grade_class": "优级",
            "net_ton": 10.0,
            "moisture_pct": 0.18,
            "rubbing_code": chain["rubbing_code"],
            "window_code": chain["window_code"],
        },
    )
    code = None
    if resp.status_code != 200:
        try:
            detail = resp.json().get("detail")
            code = detail.get("code") if isinstance(detail, dict) else None
        except Exception:  # noqa: BLE001
            code = "NON_JSON"
    with lock:
        outcomes.append((resp.status_code, code))


def test_gate_dual_sessions_two_requests_no_double_success(client):
    """双会话（晒盐员 + 化验学徒）同时对打：仅一成，另一必 409。"""
    c, store = client
    tok_salter = login(c, "salter")
    ensure_writer(store, "apprentice", "化验学徒·小砧")
    tok_apprentice = login(c, "apprentice")
    assert tok_salter != tok_apprentice

    snap, chain = _ready_chain(c, tok_salter, "dual")
    sid = snap["seal_id"]

    barrier = threading.Barrier(2)
    outcomes: list[tuple[int, str | None]] = []
    lock = threading.Lock()
    with ThreadPoolExecutor(max_workers=2) as pool:
        futs = [
            pool.submit(_fire, c, tok_salter, sid, chain, barrier, outcomes, lock),
            pool.submit(_fire, c, tok_apprentice, sid, chain, barrier, outcomes, lock),
        ]
        for f in futs:
            f.result()

    successes = [o for o in outcomes if o[0] == 200]
    blocked = [o for o in outcomes if o[0] == 409]
    assert len(outcomes) == 2, outcomes
    assert len(successes) == 1, f"证闸双会话不得双成: {outcomes}"
    assert len(blocked) == 1, f"落败方必须 409: {outcomes}"
    assert blocked[0][1] in {"GRADE_DUP", "GATE_RACE", "GATE_WINDOW_NOT_MATCHED"}, outcomes
    assert cert_count_for_seal(store, sid) == 1


def test_gate_burst_eight_requests_single_active_cert(client):
    """8 请求 / 双令牌屏障 burst：至多一成，正式证表恒一行。"""
    c, store = client
    tok_a = login(c, "salter")
    ensure_writer(store, "apprentice", "化验学徒·小砧")
    tok_b = login(c, "apprentice")

    snap, chain = _ready_chain(c, tok_a, "burst")
    sid = snap["seal_id"]

    n = 8
    barrier = threading.Barrier(n)
    outcomes: list[tuple[int, str | None]] = []
    lock = threading.Lock()
    with ThreadPoolExecutor(max_workers=n) as pool:
        futs = [
            pool.submit(
                _fire,
                c,
                tok_a if i % 2 == 0 else tok_b,
                sid,
                chain,
                barrier,
                outcomes,
                lock,
            )
            for i in range(n)
        ]
        for f in futs:
            f.result()

    assert len(outcomes) == n
    assert outcomes.count((200, None)) == 1 or sum(1 for s, _ in outcomes if s == 200) == 1, outcomes
    for status, code in outcomes:
        if status != 200:
            assert status == 409, f"非胜出请求必须 409，实际 {status} {code}"
            assert code in {"GRADE_DUP", "GATE_RACE", "GATE_WINDOW_NOT_MATCHED"}, outcomes
    assert cert_count_for_seal(store, sid) == 1


def test_gate_race_leaves_audit_and_no_ghost_certs(client):
    """争用后审计链可查：恰好一条 issue_grade 成功审计，无幽灵证。"""
    c, store = client
    tok = login(c)
    snap, chain = _ready_chain(c, tok, "audit")
    sid = snap["seal_id"]

    barrier = threading.Barrier(4)
    outcomes: list[tuple[int, str | None]] = []
    lock = threading.Lock()
    with ThreadPoolExecutor(max_workers=4) as pool:
        futs = [
            pool.submit(_fire, c, tok, sid, chain, barrier, outcomes, lock)
            for _ in range(4)
        ]
        for f in futs:
            f.result()

    assert sum(1 for status, _ in outcomes if status == 200) == 1
    rows = store.fetch_all(
        "SELECT id, cert_code FROM sb_crystal_grade WHERE brine_seal_id=? AND voided=0",
        (sid,),
    )
    assert len(rows) == 1
    audits = store.fetch_all(
        "SELECT COUNT(*) AS c FROM sb_audit_trail WHERE action='issue_grade' AND entity_id=?",
        (rows[0]["id"],),
    )
    assert audits[0]["c"] == 1
