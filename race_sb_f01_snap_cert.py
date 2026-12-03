#!/usr/bin/env python3
"""race_sb_f01_snap_cert.py —— sb_f01 证闸并发双请求对打脚本（交付物）。

流程：
  1. 用临时 SALTBRINE_DB 起真实 uvicorn（127.0.0.1 随机端口），启动时自动装载
     fixtures/seed.json（含 SLP-01 saltbrine-01 模糊拓印场景）；
  2. 复现/核验 SLP-01：对 SEAL-SB01 + saltbrine-01(模糊) 请求开证 -> 必须 409
     RUBBING_BLURRED（缺/模糊拓印不出证）；
  3. 经 HTTP 搭建两条齐套闸链（清晰拓印 + 同窗 matched + 骑缝批号一致 + 同池）；
  4. 双会话（salter 两个令牌）屏障并发【双请求】对打第一条链；
     再以 8 请求 / 双令牌屏障爆发对打第二条链；
  5. 直查 SQLite：每条链的未作废正式证必须恒为 1 行。

判定：任一链出现 >=2 个 200 或正式证行 >1 -> 打印 RACE_GATE_FAIL 并退出 1；
全部满足 -> 打印 RACE_GATE_OK 并退出 0。

用法：python3 race_sb_f01_snap_cert.py [--base-url http://127.0.0.1:13140]
      （--base-url 时不自起服务，目标服务须为已落地 sb_f01 的代码库）
"""
from __future__ import annotations

import argparse
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import httpx

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

USERNAME = "salter"
PASSWORD = "brine-demo"


def free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def wait_health(base_url: str, timeout: float = 45.0) -> None:
    deadline = time.time() + timeout
    last = ""
    with httpx.Client(base_url=base_url, timeout=5.0) as client:
        while time.time() < deadline:
            try:
                r = client.get("/api/health")
                if r.status_code == 200 and r.json().get("status") == "ok":
                    return
                last = f"health status={r.status_code}"
            except Exception as exc:  # noqa: BLE001
                last = str(exc)
            time.sleep(0.4)
    raise RuntimeError(f"服务未就绪: {last}")


def login(client: httpx.Client) -> str:
    r = client.post("/api/auth/login", json={"username": USERNAME, "password": PASSWORD})
    r.raise_for_status()
    return r.json()["token"]


def hdr(token: str) -> Dict[str, str]:
    return {"X-Saltbrine-Token": token}


def setup_ready_chain(client: httpx.Client, token: str, tag: str) -> Dict[str, Any]:
    """走真实 HTTP 搭建 蒸发->封存->拓印->开窗->骑缝批号->同窗核对 齐套链。"""
    pool = f"ZF-RACE-{tag.upper()}"
    rubbing_code = f"saltbrine-race-{tag}"
    window_code = f"WIN-RACE-{tag}"
    batch_no = f"PB-RACE-{tag.upper()}-BATCH"

    r = client.post(
        "/api/evap/readings/manual",
        headers=hdr(token),
        json={"pool_code": pool, "brix_value": 20.6, "surface_temp_c": 30.0},
    )
    r.raise_for_status()
    evap_id = r.json()["item"]["id"]

    r = client.post("/api/seal/create", headers=hdr(token), json={"evap_reading_id": evap_id})
    r.raise_for_status()
    seal = r.json()["item"]
    seal_id = seal["id"]
    stored_pool = seal.get("pool_code") or pool

    r = client.post(
        "/api/gate/rubbing",
        headers=hdr(token),
        json={
            "rubbing_code": rubbing_code,
            "batch_no": batch_no,
            "pool_code": stored_pool,
            "imprint_state": "clear",
            "seal_id": seal_id,
            "witness": "race 对打",
        },
    )
    r.raise_for_status()

    r = client.post(
        "/api/gate/window/open",
        headers=hdr(token),
        json={"rubbing_code": rubbing_code, "window_code": window_code},
    )
    r.raise_for_status()

    r = client.post(
        "/api/gate/ledger/cross-batch",
        headers=hdr(token),
        json={"window_code": window_code, "cross_batch_no": batch_no, "pool_code": stored_pool},
    )
    r.raise_for_status()

    r = client.post("/api/gate/window/verify", headers=hdr(token), json={"window_code": window_code})
    assert r.status_code == 200, f"齐套链核对失败: {r.status_code} {r.text}"

    return {
        "tag": tag,
        "seal_id": seal_id,
        "rubbing_code": rubbing_code,
        "window_code": window_code,
        "batch_no": batch_no,
    }


def fire_issue(client: httpx.Client, token: str, chain: Dict[str, Any], barrier: threading.Barrier):
    barrier.wait()
    r = client.post(
        "/api/crystal/issue",
        headers=hdr(token),
        json={
            "brine_seal_id": chain["seal_id"],
            "grade_class": "优级",
            "net_ton": 10.0,
            "moisture_pct": 0.18,
            "rubbing_code": chain["rubbing_code"],
            "window_code": chain["window_code"],
        },
    )
    code = None
    if r.status_code != 200:
        try:
            detail = r.json().get("detail")
            code = detail.get("code") if isinstance(detail, dict) else None
        except Exception:  # noqa: BLE001
            code = "NON_JSON"
    return r.status_code, code


def concurrent_hammer(
    client: httpx.Client,
    tokens: List[str],
    chain: Dict[str, Any],
    n: int,
) -> List[Tuple[int, Optional[str]]]:
    barrier = threading.Barrier(n)
    outcomes: List[Tuple[int, Optional[str]]] = []
    lock = threading.Lock()

    def worker(i: int) -> None:
        status, code = fire_issue(client, tokens[i % len(tokens)], chain, barrier)
        with lock:
            outcomes.append((status, code))

    with ThreadPoolExecutor(max_workers=n) as pool:
        list(pool.map(worker, range(n)))
    return outcomes


def active_cert_count(db_path: str, seal_id: int) -> int:
    conn = sqlite3.connect(db_path, timeout=10.0)
    try:
        row = conn.execute(
            "SELECT COUNT(*) FROM sb_crystal_grade WHERE brine_seal_id=? AND voided=0",
            (seal_id,),
        ).fetchone()
        return int(row[0])
    finally:
        conn.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="sb_f01 证闸并发对打")
    parser.add_argument("--base-url", default=None, help="外部已运行服务；默认自起 uvicorn 临时实例")
    parser.add_argument("--keep-db", action="store_true", help="保留临时数据库目录")
    args = parser.parse_args()

    proc: Optional[subprocess.Popen] = None
    db_path: Optional[str] = None
    tmpdir: Optional[tempfile.TemporaryDirectory] = None
    base_url = args.base_url

    try:
        if base_url is None:
            tmpdir = tempfile.TemporaryDirectory(prefix="sb_race_")
            db_path = str(Path(tmpdir.name) / "race.db")
            port = free_port()
            base_url = f"http://127.0.0.1:{port}"
            env = dict(os.environ)
            env["SALTBRINE_DB"] = db_path
            env["SALTBRINE_PORT"] = str(port)
            proc = subprocess.Popen(
                [sys.executable, "-m", "uvicorn", "app:app", "--host", "127.0.0.1",
                 "--port", str(port), "--log-level", "warning"],
                cwd=str(ROOT),
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )
            print(f"[race] 自起 uvicorn -> {base_url} db={db_path} pid={proc.pid}")
            wait_health(base_url)
        else:
            print(f"[race] 使用外部服务 {base_url}")

        failures: List[str] = []
        with httpx.Client(base_url=base_url, timeout=30.0) as client:
            tok_a = login(client)
            tok_b = login(client)  # 同账号两个会话令牌 = 双会话
            print(f"[race] 双会话令牌就绪: A={tok_a[:8]}... B={tok_b[:8]}...")

            # ---- SLP-01：saltbrine-01 模糊拓印缺批，必须被挡 ----
            state = client.get("/api/gate/state", headers=hdr(tok_a),
                               params={"rubbing_code": "saltbrine-01"})
            state.raise_for_status()
            sb01 = state.json()["item"]
            sb01_seal_id = (sb01.get("seal") or {}).get("id") or (
                (sb01.get("rubbing") or {}).get("seal_id")
            )
            print(f"[SLP-01] saltbrine-01 gate_state={sb01.get('gate_state')} "
                  f"ready={sb01.get('ready')} seal_id={sb01_seal_id}")
            slp = client.post(
                "/api/crystal/issue",
                headers=hdr(tok_a),
                json={
                    "brine_seal_id": sb01_seal_id,
                    "grade_class": "一级",
                    "net_ton": 10.0,
                    "moisture_pct": 0.2,
                    "rubbing_code": "saltbrine-01",
                    "window_code": "WIN-SB01-0612",
                },
            )
            slp_code = None
            try:
                slp_code = slp.json().get("detail", {}).get("code")
            except Exception:  # noqa: BLE001
                pass
            print(f"[SLP-01] 缺/模糊批开证 -> HTTP {slp.status_code} code={slp_code}")
            if not (slp.status_code == 409 and slp_code == "RUBBING_BLURRED"):
                failures.append(f"SLP-01 未按预期拦截: {slp.status_code} {slp.text[:200]}")
                print("[SLP-01][RED] 缺批绿灯出证仍存在！")
            else:
                print("[SLP-01][OK] 铜锣响时核拓印，模糊 saltbrine-01 被拒，正式证零增")

            # ---- 双会话双请求对打 ----
            dual = setup_ready_chain(client, tok_a, "dual")
            print(f"[race-dual] 齐套链 seal_id={dual['seal_id']} window={dual['window_code']}")
            dual_outcomes = concurrent_hammer(client, [tok_a, tok_b], dual, 2)
            print(f"[race-dual] 双请求结果: {dual_outcomes}")
            dual_ok = [o for o in dual_outcomes if o[0] == 200]
            dual_409 = [o for o in dual_outcomes if o[0] == 409]
            if len(dual_ok) != 1 or len(dual_409) != 1:
                failures.append(f"dual 双会话未做到一成一拒: {dual_outcomes}")
            if db_path:
                cnt = active_cert_count(db_path, dual["seal_id"])
                print(f"[race-dual] SQLite 活跃正式证行数={cnt}")
                if cnt != 1:
                    failures.append(f"dual 正式证行数={cnt}，应为 1")

            # ---- 8 请求双令牌爆发对打 ----
            burst = setup_ready_chain(client, tok_a, "burst")
            print(f"[race-burst] 齐套链 seal_id={burst['seal_id']} window={burst['window_code']}")
            burst_outcomes = concurrent_hammer(client, [tok_a, tok_b], burst, 8)
            print(f"[race-burst] 8 连结果: {burst_outcomes}")
            burst_ok = [o for o in burst_outcomes if o[0] == 200]
            burst_bad = [o for o in burst_outcomes if o[0] != 200 and o[0] != 409]
            allowed_race_codes = {"GRADE_DUP", "GATE_RACE", "GATE_WINDOW_NOT_MATCHED"}
            bad_codes = [c for _, c in burst_outcomes if c not in allowed_race_codes and c is not None]
            if len(burst_ok) != 1:
                failures.append(f"burst 成功数={len(burst_ok)}，应为 1: {burst_outcomes}")
            if burst_bad or bad_codes:
                failures.append(f"burst 存在非预期落败响应: {burst_outcomes}")
            if db_path:
                cnt = active_cert_count(db_path, burst["seal_id"])
                print(f"[race-burst] SQLite 活跃正式证行数={cnt}")
                if cnt != 1:
                    failures.append(f"burst 正式证行数={cnt}，应为 1")

        if failures:
            print("\n===== RACE_GATE_FAIL =====")
            for f in failures:
                print(" -", f)
            return 1
        print("\n===== RACE_GATE_OK: SLP-01 缺批被挡；双会话双请求与 8 连爆发均仅一成，正式证恒一行 =====")
        return 0
    finally:
        if proc is not None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
        if tmpdir is not None and not args.keep_db:
            tmpdir.cleanup()


if __name__ == "__main__":
    raise SystemExit(main())
