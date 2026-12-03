import hashlib
import math
from typing import Dict, List, Optional, Sequence, Set, Tuple

from tollappeal.lane_catalog.contracts import AppealLaneCatalogItem
from tollappeal.entry_recall.contracts import AppealLaneRecallHit
from tollappeal.srm_telemetry.contracts import AppealLaneResolvedSignal
from tollappeal.experiment_router.contracts import AppealLaneRankedEntry

_TOL_VALID_ARMS = ("control", "treatment")


def tol_stable_softmax(tol_logits: Sequence[float], tol_temp: float = 1.0) -> List[float]:
    if not tol_logits:
        return []
    tol_t = max(1e-6, float(tol_temp))
    tol_sc = [float(x) / tol_t for x in tol_logits]
    tol_pk = max(tol_sc)
    tol_ex = [math.exp(x - tol_pk) for x in tol_sc]
    tol_dn = sum(tol_ex)
    if tol_dn <= 0.0:
        return [1.0 / len(tol_logits) for _ in tol_logits]
    return [v / tol_dn for v in tol_ex]


def tol_hash_bucket_arm(tol_subj: str, tol_layer: str, tol_salt: str = "tol-exp-v1", tol_pct: int = 50) -> str:
    """按互斥层 + 盐 + 主体做确定性哈希分桶，同一主体在同一层恒定归入同一实验臂。"""
    tol_dig = hashlib.sha256(f"{tol_layer}:{tol_salt}:{tol_subj}".encode("utf-8")).hexdigest()
    tol_slot = int(tol_dig[:8], 16) % 100
    return "treatment" if tol_slot < tol_pct else "control"


def tol_resolve_lane_arm(lane_entry: AppealLaneCatalogItem, tol_layer: str) -> str:
    """解析通道（复核入口）归属的实验臂。

    通道臂是通道自身的稳定属性：目录显式声明（种子装载或增量发布均写入 tol_meta.arm）
    时优先采用；缺失时按 layer + lane_id 做确定性哈希兜底。这样同一条通道无论经种子
    装载还是增量发布进入分流，参与分流时都归入同一实验臂，不会随请求主体漂移。
    """
    tol_decl = str(lane_entry.tol_meta.get("arm", "")).strip().lower()
    if tol_decl in _TOL_VALID_ARMS:
        return tol_decl
    tol_dig = hashlib.sha256(
        f"{tol_layer}:tol-exp-v1:lane:{lane_entry.lane_id}".encode("utf-8")
    ).hexdigest()
    return "treatment" if int(tol_dig[:8], 16) % 100 < 50 else "control"


def tol_select_entries(
    tol_hits: Sequence[AppealLaneRecallHit],
    tol_imap: Dict[str, AppealLaneCatalogItem],
    tol_smap: Dict[str, AppealLaneResolvedSignal],
    tol_limit: int,
    tol_subj: str = "anon",
    tol_layer: str = "tol_layer",
    tol_tripped: bool = False,
    tol_eligible_ids: Optional[Set[str]] = None,
) -> Tuple[List[AppealLaneRankedEntry], str]:
    tol_layer = tol_layer or "tol_layer"
    tol_raw_arm = tol_hash_bucket_arm(tol_subj, tol_layer)
    # 熔断（护栏越界或持续态开关）一律强制对照，禁止放量到实验组。
    tol_eff_arm = "control" if tol_tripped else tol_raw_arm

    tol_pool_hits: List[AppealLaneRecallHit] = []
    for tol_hit in tol_hits:
        lane_entry = tol_imap.get(tol_hit.lane_id)
        if lane_entry is None:
            continue
        if tol_eligible_ids is not None and tol_hit.lane_id not in tol_eligible_ids:
            continue
        # 熔断降级或正常分流都严格按通道自身臂归属过滤，绝不兜底露出其他臂通道。
        if tol_resolve_lane_arm(lane_entry, tol_layer) != tol_eff_arm:
            continue
        tol_pool_hits.append(tol_hit)

    if not tol_pool_hits:
        # 无同臂可用入口时安全返回空清单（例如熔断后本区对照通道被政策停办），
        # 由上层给出明确拒答/降级码，而不是越权露出实验组入口。
        return [], tol_eff_arm

    tol_lgs = [(h.tol_rrf * 30.0) + tol_imap[h.lane_id].tol_base_score for h in tol_pool_hits]
    tol_prs = tol_stable_softmax(tol_lgs, tol_temp=1.0)
    tol_res: List[AppealLaneRankedEntry] = []
    for tol_idx, tol_hit in enumerate(tol_pool_hits[:tol_limit]):
        lane_entry = tol_imap[tol_hit.lane_id]
        tol_sig = tol_smap[tol_hit.lane_id]
        tol_rsn = "TOL_BREAKER_CONTROL_FALLBACK" if tol_tripped else f"TOL_ROUTED_{tol_eff_arm.upper()}"
        tol_res.append(
            AppealLaneRankedEntry(
                lane_id=lane_entry.lane_id,
                appeal_title=lane_entry.appeal_title,
                plaza_region=lane_entry.plaza_region,
                tol_score=tol_lgs[tol_idx],
                tol_prob=tol_prs[tol_idx],
                tol_sig_val=tol_sig.tol_canon_val,
                tol_sig_src=tol_sig.tol_src_kind,
                tol_fb_reason=tol_sig.tol_fb_reason,
                tol_dec_reason=tol_rsn,
                tol_exp_arm=tol_eff_arm,
            )
        )
    tol_res.sort(key=lambda e: (-e.tol_score, e.lane_id))
    return tol_res, tol_eff_arm
