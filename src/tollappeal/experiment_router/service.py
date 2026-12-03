import json
import sqlite3
from typing import Any, Dict, List, Optional, Sequence

from tollappeal.lane_catalog.contracts import AppealLaneCatalogItem
from tollappeal.entry_recall.contracts import AppealLaneRecallResult
from tollappeal.srm_telemetry.contracts import AppealLaneSignalBundle
from tollappeal.experiment_router.contracts import AppealLaneRankingPlan
from tollappeal.experiment_router.mutex_bucketer import tol_select_entries

_TOL_GLOBAL_BREAKER_KEY = "tol_experiment_breaker"
_TOL_REGION_BREAKER_PREFIX = "tol_experiment_breaker:region:"


def tol_region_breaker_key(tol_region: str) -> str:
    return f"{_TOL_REGION_BREAKER_PREFIX}{tol_region.strip()}"


class AppealLaneRankerService:
    def __init__(self, tol_conn: Optional[sqlite3.Connection] = None) -> None:
        self._tol_conn = tol_conn

    # ---- 熔断开关读取 ------------------------------------------------------
    def _read_breaker_row(self, tol_key: str) -> Optional[Dict[str, Any]]:
        if self._tol_conn is None:
            return None
        tol_row = self._tol_conn.execute(
            "SELECT tol_state_json FROM tol_runtime_state WHERE tol_state_key = ?",
            (tol_key,),
        ).fetchone()
        if tol_row is None:
            return None
        return json.loads(tol_row[0])

    def is_tol_breaker_tripped(self, tol_region: str = "") -> bool:
        """全局开关或目标路段开关任一跳闸即视为熔断；两者均不影响无关路段。"""
        if self._tol_conn is None:
            return False
        tol_global = self._read_breaker_row(_TOL_GLOBAL_BREAKER_KEY)
        if bool((tol_global or {}).get("tripped", False)):
            return True
        tol_region = tol_region.strip()
        if tol_region:
            tol_local = self._read_breaker_row(tol_region_breaker_key(tol_region))
            if bool((tol_local or {}).get("tripped", False)):
                return True
        return False

    def breaker_tol_scope(self, tol_region: str = "") -> str:
        tol_region = tol_region.strip()
        if self._tol_conn is None:
            return "region:" + tol_region if tol_region else "global"
        tol_global = self._read_breaker_row(_TOL_GLOBAL_BREAKER_KEY)
        if bool((tol_global or {}).get("tripped", False)):
            return "global"
        if tol_region:
            tol_local = self._read_breaker_row(tol_region_breaker_key(tol_region))
            if bool((tol_local or {}).get("tripped", False)):
                return f"region:{tol_region}"
        return ""

    def list_tol_breaker_states(self) -> List[Dict[str, Any]]:
        if self._tol_conn is None:
            return []
        tol_rows = self._tol_conn.execute(
            "SELECT tol_state_key, tol_state_json, tol_updated_at FROM tol_runtime_state "
            "WHERE tol_state_key = ? OR tol_state_key LIKE ? ORDER BY tol_state_key ASC",
            (_TOL_GLOBAL_BREAKER_KEY, _TOL_REGION_BREAKER_PREFIX + "%"),
        ).fetchall()
        tol_out: List[Dict[str, Any]] = []
        for tol_key, tol_json, tol_at in tol_rows:
            tol_doc = json.loads(tol_json)
            tol_scope = "global" if tol_key == _TOL_GLOBAL_BREAKER_KEY else tol_key[len(_TOL_REGION_BREAKER_PREFIX):]
            tol_out.append(
                {
                    "scope": tol_scope,
                    "tripped": bool(tol_doc.get("tripped", False)),
                    "reason": str(tol_doc.get("reason", "")),
                    "updated_at": tol_at,
                }
            )
        return tol_out

    # ---- 熔断开关写入 ------------------------------------------------------
    def _write_breaker(self, tol_key: str, tol_tripped: bool, tol_rsn: str, tol_at: str) -> None:
        tol_doc = json.dumps({"tripped": tol_tripped, "reason": tol_rsn}, ensure_ascii=False)
        with self._tol_conn:
            self._tol_conn.execute(
                "INSERT INTO tol_runtime_state (tol_state_key, tol_state_json, tol_updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(tol_state_key) DO UPDATE SET tol_state_json=excluded.tol_state_json, tol_updated_at=excluded.tol_updated_at",
                (tol_key, tol_doc, tol_at),
            )
            # 熔断状态属于限制/授权域：跳闸与复位都推进 restriction 世代，
            # 使切回对照或政策停办前签发的旧稽核回执立即判为失效。
            self._tol_conn.execute(
                "UPDATE tol_edition_ledger SET tol_generation = tol_generation + 1, tol_updated_at = ? WHERE tol_domain_slot = ?",
                (tol_at, "restriction"),
            )

    def trip_tol_breaker(self, tol_rsn: str, tol_at: str, tol_region: str = "") -> Dict[str, Any]:
        tol_region = tol_region.strip()
        if self._tol_conn is None:
            return {"tripped": True, "reason": tol_rsn, "scope": f"region:{tol_region}" if tol_region else "global"}
        tol_key = tol_region_breaker_key(tol_region) if tol_region else _TOL_GLOBAL_BREAKER_KEY
        tol_scope = f"region:{tol_region}" if tol_region else "global"
        self._write_breaker(tol_key, True, tol_rsn, tol_at)
        return {"tripped": True, "reason": tol_rsn, "scope": tol_scope}

    def reset_tol_breaker(self, tol_at: str, tol_region: str = "") -> Dict[str, Any]:
        tol_region = tol_region.strip()
        if self._tol_conn is None:
            return {"tripped": False, "scope": f"region:{tol_region}" if tol_region else "global"}
        tol_key = tol_region_breaker_key(tol_region) if tol_region else _TOL_GLOBAL_BREAKER_KEY
        tol_scope = f"region:{tol_region}" if tol_region else "global"
        self._write_breaker(tol_key, False, "", tol_at)
        return {"tripped": False, "scope": tol_scope}

    # ---- 重排 --------------------------------------------------------------
    def rank_tol_candidates(
        self,
        tol_rec: AppealLaneRecallResult,
        lane_entries: Sequence[AppealLaneCatalogItem],
        tol_bundle: AppealLaneSignalBundle,
        tol_limit: int = 5,
        tol_subj: str = "",
        tol_layer: str = "",
        tol_at: str = "2026-12-02T10:00:00Z",
        tol_region: str = "",
    ) -> AppealLaneRankingPlan:
        tol_region = (tol_region or tol_bundle.tol_guardrail.tol_scope_region).strip()
        if not tol_rec.tol_hits:
            tol_ref = "TOL_REFUSED_NO_AUTHORIZED_EVIDENCE" if "experiment" == "dialog_rag" else ""
            return AppealLaneRankingPlan(
                tol_outcome_code=tol_rec.tol_status,
                tol_entries=(),
                tol_answer=tol_ref,
                tol_scope_region=tol_region,
            )

        tol_persisted = self.is_tol_breaker_tripped(tol_region)
        tol_guard_breach = tol_bundle.tol_guardrail.tol_breached
        tol_trip = bool(tol_persisted or tol_guard_breach)
        tol_rmsg = tol_bundle.tol_guardrail.tol_breach_msg or (
            "TOL_PERSISTED_BREAKER" if tol_persisted else ""
        )
        # 护栏越界仅自动跳闸到本路段，避免共享入口把故障带到其他路段或全网停摆。
        if tol_guard_breach and not tol_persisted and self._tol_conn is not None and tol_region:
            self.trip_tol_breaker(tol_rmsg, tol_at=tol_at, tol_region=tol_region)
        tol_scope = self.breaker_tol_scope(tol_region) if tol_trip else ""

        # 熔断仅作用于本次请求的目标路段：护栏按 plaza_region 分域统计，其他路段查询
        # 既不会触发本路段跳闸，也不会读到本路段的持续态开关，从而维持正常分流。
        tol_imap = {it.lane_id: it for it in lane_entries}
        tol_ents, tol_arm = tol_select_entries(
            tol_rec.tol_hits,
            tol_imap,
            tol_bundle.tol_signals,
            tol_limit=tol_limit,
            tol_subj=tol_subj or "anon",
            tol_layer=tol_layer or "tol_primary",
            tol_tripped=tol_trip,
        )

        tol_outcome = tol_rec.tol_status
        if tol_trip and not tol_ents:
            # 熔断降级后本区对照通道也被政策停办：不越权露出实验组，显式拒答。
            tol_outcome = "TOL_BREAKER_NO_CONTROL_ENTRY"
        elif tol_trip:
            tol_outcome = "TOL_BREAKER_FALLBACK"

        return AppealLaneRankingPlan(
            tol_outcome_code=tol_outcome,
            tol_entries=tuple(tol_ents),
            tol_exp_arm=tol_arm,
            tol_tripped=tol_trip,
            tol_trip_msg=tol_rmsg,
            tol_scope_region=tol_region,
            tol_breaker_scope=tol_scope,
        )
