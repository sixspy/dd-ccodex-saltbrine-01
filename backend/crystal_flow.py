"""结晶出盐分级证（sb_f01 · 甲口径）。

正确性口径择【甲】落地，不与乙（影子分级草案簿）混用：
``issue_formal_grade`` 把「卤度封存齐备性 + 拓印/骑缝批号同窗核对」与
正式证 INSERT、审计 INSERT 捆进**同一个数据库事务**（同一连接、同一把 store 锁）。
快照/拓印/窗口/闸册任一不齐，或并发争用触发部分唯一索引，事务整段回滚，
``sb_crystal_grade`` 正式证表零增、``sb_audit_trail`` 的 issue_grade 零增。
"""
from __future__ import annotations

import json
import secrets
import sqlite3
from typing import Any, Dict, List, Optional

from backend.gate_flow import GateLedgerFlow
from backend.identity import OperatorProfile
from backend.policy import BrinePolicy, PolicyViolation
from backend.bindings import StoreBindingMixin
from backend.store import SaltbrineStore


def _cert_code() -> str:
    return "CERT-" + secrets.token_hex(4).upper()


class CrystalGradeFlow(StoreBindingMixin):
    def __init__(
        self,
        store: Optional[SaltbrineStore] = None,
        policy: Optional[BrinePolicy] = None,
        gate: Optional[GateLedgerFlow] = None,
    ) -> None:
        super().__init__(store)
        self._policy_override = policy
        self._gate_override = gate

    @property
    def policy(self) -> BrinePolicy:
        if self._policy_override is not None:
            return self._policy_override
        return BrinePolicy(self.store)

    @property
    def gate(self) -> GateLedgerFlow:
        if self._gate_override is not None:
            return self._gate_override
        # 绑定同一个 store 实例：开证事务与闸判定共用线程连接与 RLock
        return GateLedgerFlow(self.store)

    def list_certs(self, only_qualified: bool = False, limit: int = 60) -> List[Dict[str, Any]]:
        sql = """
            SELECT g.*, s.seal_code, s.sealed_brix
            FROM sb_crystal_grade g
            JOIN sb_brine_seal s ON s.id=g.brine_seal_id
            WHERE g.voided=0
        """
        params: List[Any] = []
        if only_qualified:
            sql += " AND g.qualified=1"
        sql += " ORDER BY g.issued_at DESC LIMIT ?"
        params.append(limit)
        return self.store.fetch_all(sql, tuple(params))

    def get_cert(self, cert_id: int) -> Optional[Dict[str, Any]]:
        return self.store.fetch_one(
            """
            SELECT g.*, s.seal_code, s.status AS seal_status
            FROM sb_crystal_grade g
            JOIN sb_brine_seal s ON s.id=g.brine_seal_id
            WHERE g.id=?
            """,
            (cert_id,),
        )

    def issue_formal_grade(
        self,
        actor: OperatorProfile,
        brine_seal_id: int,
        grade_class: str,
        net_ton: float,
        moisture_pct: float,
        rubbing_code: Optional[str] = None,
        window_code: Optional[str] = None,
    ) -> Dict[str, Any]:
        # 纯指标判定，不写库；不达标直接拒绝（无需回滚）。
        qualified = self.policy.evaluate_grade_quality(moisture_pct, net_ton, grade_class)
        if not qualified:
            raise PolicyViolation(
                "GRADE_QUALITY",
                "分级指标未达标，不能签发合格正式分级证",
            )

        code = _cert_code()
        issued = self.store.now_iso()
        cid: Optional[int] = None
        try:
            with self.store.transaction() as conn:
                # 1) 闸口齐备性在同一事务连接内复检（甲：开证与齐备性捆事务）
                gate_ctx = self.gate.assert_complete_for_issue(
                    conn, brine_seal_id, rubbing_code, window_code
                )
                # 2) 活跃正式证去重（应用层先挡一次；部分唯一索引兜底跨会话/跨进程）
                prior = conn.execute(
                    """
                    SELECT id FROM sb_crystal_grade
                    WHERE brine_seal_id=? AND voided=0
                    """,
                    (brine_seal_id,),
                ).fetchone()
                if prior:
                    raise PolicyViolation(
                        "GRADE_DUP", "该封存快照已关联未作废分级证，证闸拒绝重复开证"
                    )
                # 3) 正式证 INSERT（与判定同事务）
                cur = conn.execute(
                    """
                    INSERT INTO sb_crystal_grade(
                        cert_code, brine_seal_id, grade_class, net_ton, moisture_pct,
                        issued_at, issuer, qualified, voided
                    ) VALUES (?,?,?,?,?,?,?,1,0)
                    """,
                    (
                        code,
                        brine_seal_id,
                        grade_class,
                        net_ton,
                        moisture_pct,
                        issued,
                        actor.display_name,
                    ),
                )
                cid = int(cur.lastrowid or 0)
                # 4) 审计同事务写入：事务回滚则审计一并消失
                conn.execute(
                    """
                    INSERT INTO sb_audit_trail(
                        action, entity, entity_id, actor, detail_json, logged_at
                    ) VALUES ('issue_grade','crystal_grade',?,?,?,?)
                    """,
                    (
                        cid,
                        actor.username,
                        json.dumps(
                            {
                                "cert_code": code,
                                "grade_class": grade_class,
                                "net_ton": net_ton,
                                "rubbing_code": gate_ctx["rubbing"]["rubbing_code"],
                                "window_code": gate_ctx["window"]["window_code"],
                                "cross_batch_no": gate_ctx["ledger"]["cross_batch_no"],
                                "gate_state": "matched",
                            },
                            ensure_ascii=False,
                        ),
                        issued,
                    ),
                )
        except sqlite3.IntegrityError as exc:
            # 部分唯一索引 ux_sb_grade_active_seal 兜底：双会话/多进程争用仅一成
            raise PolicyViolation(
                "GATE_RACE",
                "证闸并发争用：同一封存快照仅允许一张未作废正式分级证",
            ) from exc

        return self.get_cert(cid or 0) or {}

    def try_draft_without_seal(
        self,
        actor: OperatorProfile,
        brine_seal_id: int,
        grade_class: str,
        net_ton: float,
        moisture_pct: float,
    ) -> Dict[str, Any]:
        """仅用于前端演示被挡路径；绝不写入未封存/未核拓印快照的分级证。

        甲口径下没有影子草案簿：缺少闸链时直接由开证事务回滚拒绝。
        """
        seal = self.store.fetch_one("SELECT status FROM sb_brine_seal WHERE id=?", (brine_seal_id,))
        if not seal:
            raise PolicyViolation("SEAL_MISSING", "快照不存在")
        if seal["status"] != "sealed":
            raise PolicyViolation("SEAL_NOT_SEALED", "未封存卤度快照禁止出正式分级证")
        return self.issue_formal_grade(actor, brine_seal_id, grade_class, net_ton, moisture_pct)

    def void_cert(self, actor: OperatorProfile, cert_id: int, reason: str) -> Dict[str, Any]:
        cert = self.get_cert(cert_id)
        if not cert:
            raise PolicyViolation("CERT_MISSING", "分级证不存在")
        mound = self.store.fetch_one("SELECT id FROM sb_salt_mound WHERE grade_cert_id=?", (cert_id,))
        if mound:
            raise PolicyViolation("CERT_HAS_MOUND", "已入库堆坨，禁止作废分级证")
        self.store.execute("UPDATE sb_crystal_grade SET voided=1, qualified=0 WHERE id=?", (cert_id,))
        self.store.audit("void_cert", "crystal_grade", cert_id, actor.username, {"reason": reason})
        return self.get_cert(cert_id) or {}
