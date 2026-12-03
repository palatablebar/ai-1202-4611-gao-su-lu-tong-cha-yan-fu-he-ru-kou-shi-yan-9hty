"""分域熔断、通道臂确定性归属与降级不越权回归测试。

覆盖需求：
- 华东护栏（SRM 失衡/失败率）越界仅熔断本路段，不连带其他路段，也不全网停摆；
- 熔断降级严格只放对照通道，对照被政策停办时不越权露出实验组入口；
- 同一通道无论种子装载还是增量发布，参与分流都归入同一实验臂；
- 切回对照（跳闸/复位）或政策停办后，受影响旧稽核回执判为失效。
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from tollappeal.db_store import TollAuditLedger
from tollappeal.seed_loader import load_tol_baseline_seed
from tollappeal.appeal_parser.service import AppealLaneLexiconService
from tollappeal.lane_catalog.service import AppealLaneCatalogService
from tollappeal.policy_freeze_gate.service import AppealLaneRestrictionService
from tollappeal.entry_recall.service import AppealLaneRecallService
from tollappeal.srm_telemetry.service import AppealLaneTelemetryService
from tollappeal.srm_telemetry.guardrail_stats import tol_compute_srm_guardrail
from tollappeal.experiment_router.service import AppealLaneRankerService
from tollappeal.experiment_router.mutex_bucketer import (
    tol_hash_bucket_arm,
    tol_resolve_lane_arm,
    tol_select_entries,
)
from tollappeal.guardrail_ledger.service import AppealLaneAuditService


class TestRegionScopedBreaker(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = TollAuditLedger(Path(self._tmp.name) / "tollappeal.sqlite3")
        load_tol_baseline_seed(self.store.connection)
        self.lex = AppealLaneLexiconService(self.store.connection)
        self.cat = AppealLaneCatalogService(self.store.connection)
        self.rest = AppealLaneRestrictionService(self.store.connection)
        self.recall = AppealLaneRecallService()
        self.tel = AppealLaneTelemetryService(self.store.connection)
        self.ranker = AppealLaneRankerService(self.store.connection)
        self.audit = AppealLaneAuditService(self.store.connection)
        self.at_breach = "2026-12-02T20:00:00Z"

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def _rank(self, at: str, zone: str, subj: str = "driver-8821", layer: str = "green_entry"):
        items = self.cat.list_tol_items()
        parsed = self.lex.parse_tol_request("活鱼水车申诉 水产", at)
        vis = self.rest.evaluate_tol_items(items, at, None)
        rec = self.recall.retrieve_tol_candidates(parsed, items, vis, zone)
        bundle = self.tel.resolve_tol_bundle(items, at, tol_region=zone)
        return items, bundle, self.ranker.rank_tol_candidates(
            rec, items, bundle, 5, subj, layer, at, tol_region=zone
        )

    def test_guardrail_is_region_scoped(self) -> None:
        """华东越界读数不应让西南路段护栏判越界。"""
        items = self.cat.list_tol_items()
        region_map = {it.lane_id: it.plaza_region for it in items}
        readings = self.tel.list_tol_points()
        east = tol_compute_srm_guardrail(readings, self.at_breach, tol_region="华东主线", tol_region_map=region_map)
        west = tol_compute_srm_guardrail(readings, self.at_breach, tol_region="西南主线", tol_region_map=region_map)
        self.assertTrue(east.tol_breached)
        self.assertEqual(east.tol_scope_region, "华东主线")
        # 西南只有 treatment 读数且无失败越界，不应因华东样本而判越界。
        self.assertFalse(west.tol_breached)
        self.assertEqual(west.tol_scope_region, "西南主线")

    def test_breach_trips_only_target_region_and_keeps_control_only(self) -> None:
        """华东越界：本路段熔断、仅返回对照入口，且不露出实验组通道。"""
        items, bundle, plan = self._rank(self.at_breach, "华东主线")
        self.assertTrue(plan.tol_tripped)
        self.assertEqual(plan.tol_breaker_scope, "region:华东主线")
        self.assertEqual(plan.tol_exp_arm, "control")
        ids = [e.lane_id for e in plan.tol_entries]
        self.assertIn("TOL-1101", ids)            # 对照入口保留
        self.assertNotIn("TOL-1102", ids)         # 实验入口不得露出
        self.assertTrue(all(e.tol_exp_arm == "control" for e in plan.tol_entries))
        # 持续态开关按路段持久化。
        self.assertTrue(self.ranker.is_tol_breaker_tripped("华东主线"))
        self.assertFalse(self.ranker.is_tol_breaker_tripped("西南主线"))

    def test_other_region_not_affected_by_breach(self) -> None:
        """华东跳闸后，西南路段查询维持正常分流，不被共享入口连带熔断。"""
        self._rank(self.at_breach, "华东主线")  # 先触发华东跳闸
        # 找一个哈希到 treatment 的主体，西南 TOL-1105 即 treatment 通道。
        subj = next(s for s in (f"driver-{i}" for i in range(200))
                    if tol_hash_bucket_arm(s, "green_entry") == "treatment")
        _, _, plan_west = self._rank("2026-12-02T20:05:00Z", "西南主线", subj=subj)
        self.assertFalse(plan_west.tol_tripped)
        self.assertEqual(plan_west.tol_breaker_scope, "")
        self.assertEqual(plan_west.tol_exp_arm, "treatment")
        self.assertTrue(all(e.tol_exp_arm == "treatment" for e in plan_west.tol_entries))

    def test_no_treatment_exposure_when_control_halted_during_breaker(self) -> None:
        """熔断期间本区对照通道被政策停办：降级返回空/拒答，绝不越权露出实验组。"""
        self._rank(self.at_breach, "华东主线")  # 触发熔断
        self.rest.set_tol_restriction(
            {
                "item_id": "TOL-1101",
                "reason": "POLICY_HALT_CONTROL_LANE",
                "win_start": "2026-01-01T00:00:00Z",
                "win_end": "2027-01-01T00:00:00Z",
                "suspended": True,
            },
            "2026-12-02T20:10:00Z",
        )
        _, _, plan = self._rank("2026-12-02T20:15:00Z", "华东主线")
        self.assertTrue(plan.tol_tripped)
        self.assertEqual(plan.tol_outcome_code, "TOL_BREAKER_NO_CONTROL_ENTRY")
        self.assertEqual(plan.tol_entries, ())

    def test_arm_strict_routing_when_healthy(self) -> None:
        """未熔断时严格按主体臂过滤：treatment 主体不见对照，反之亦然。"""
        at = "2026-12-02T10:00:00Z"
        subj_t = next(s for s in (f"driver-{i}" for i in range(200))
                      if tol_hash_bucket_arm(s, "green_entry") == "treatment")
        _, _, plan_t = self._rank(at, "华东主线", subj=subj_t)
        self.assertFalse(plan_t.tol_tripped)
        self.assertEqual(plan_t.tol_exp_arm, "treatment")
        ids_t = [e.lane_id for e in plan_t.tol_entries]
        self.assertIn("TOL-1102", ids_t)
        self.assertNotIn("TOL-1101", ids_t)

        _, _, plan_c = self._rank(at, "华东主线", subj="driver-8821")
        self.assertEqual(plan_c.tol_exp_arm, "control")
        ids_c = [e.lane_id for e in plan_c.tol_entries]
        self.assertIn("TOL-1101", ids_c)
        self.assertNotIn("TOL-1102", ids_c)


class TestChannelArmDeterminism(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = TollAuditLedger(Path(self._tmp.name) / "tollappeal.sqlite3")
        load_tol_baseline_seed(self.store.connection)
        self.cat = AppealLaneCatalogService(self.store.connection)

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def test_seed_loaded_channel_keeps_declared_arm(self) -> None:
        """种子装载须把 arm/layer 写进入口 meta，通道臂与声明一致。"""
        items = {it.lane_id: it for it in self.cat.list_tol_items()}
        self.assertEqual(items["TOL-1101"].tol_meta.get("arm"), "control")
        self.assertEqual(items["TOL-1102"].tol_meta.get("arm"), "treatment")
        self.assertEqual(tol_resolve_lane_arm(items["TOL-1101"], "green_entry"), "control")
        self.assertEqual(tol_resolve_lane_arm(items["TOL-1102"], "green_entry"), "treatment")

    def test_incremental_publish_keeps_same_arm_as_seed_channel(self) -> None:
        """增量发布保留 arm 声明；同一通道经不同装载方式臂归属一致且稳定。"""
        rows = [
            {
                "item_id": "TOL-1301", "title": "增量对照入口", "zone": "华东主线", "code": "GRN-X-A",
                "tags": ["鲜活水产绿通查验复核", "对照组"], "base_metric": 170.0, "base_score": 0.88,
                "exposure_pos": 2, "is_new": True, "arm": "control", "layer": "green_entry",
                "window_start": "2026-01-01T00:00:00Z", "window_end": "2027-06-01T00:00:00Z",
            },
            {
                "item_id": "TOL-1302", "title": "增量无臂声明入口", "zone": "华东主线", "code": "GRN-X-B",
                "tags": ["鲜活水产绿通查验复核"], "base_metric": 172.0, "base_score": 0.87,
                "exposure_pos": 3, "is_new": True, "layer": "green_entry",
                "window_start": "2026-01-01T00:00:00Z", "window_end": "2027-06-01T00:00:00Z",
            },
        ]
        gen = self.cat.current_tol_cat_gen()
        self.cat.stage_tol_batch("b-arm", rows, "2026-12-02T11:00:00Z")
        self.cat.publish_tol_batch("b-arm", gen, "2026-12-02T11:05:00Z")
        items = {it.lane_id: it for it in self.cat.list_tol_items()}
        declared = items["TOL-1301"]
        self.assertEqual(declared.tol_meta.get("arm"), "control")
        self.assertEqual(tol_resolve_lane_arm(declared, "green_entry"), "control")
        # 无声明时按 lane_id 确定性兜底，多次解析恒定。
        implicit = items["TOL-1302"]
        arm_once = tol_resolve_lane_arm(implicit, "green_entry")
        self.assertIn(arm_once, ("control", "treatment"))
        self.assertEqual(tol_resolve_lane_arm(implicit, "green_entry"), arm_once)

    def test_selector_never_falls_back_to_other_arm(self) -> None:
        """分桶器在同臂无候选时返回空，不兜底露出另一臂通道。"""
        items = {it.lane_id: it for it in self.cat.list_tol_items()}
        # 构造仅含 treatment 通道的命中，熔断（强制 control）时必须返回空。
        from tollappeal.entry_recall.contracts import AppealLaneRecallHit
        hits = [
            AppealLaneRecallHit(
                lane_id="TOL-1102", tol_bm25=1.0, tol_sec_raw=1.0, tol_rrf=1.0,
                tol_ips=1.0, tol_matched=("水产",), tol_ch_note="x",
            )
        ]
        smap = {lid: _FakeSignal(lid) for lid in items}
        ents, arm = tol_select_entries(
            hits, items, smap, tol_limit=5, tol_subj="driver-8821",
            tol_layer="green_entry", tol_tripped=True,
        )
        self.assertEqual(arm, "control")
        self.assertEqual(ents, [])


class _FakeSignal:
    def __init__(self, lane_id: str) -> None:
        self.lane_id = lane_id
        self.tol_canon_val = 100.0
        self.tol_src_kind = "catalog_fallback"
        self.tol_fb_reason = "test"


class TestReceiptInvalidationOnSwitch(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = TollAuditLedger(Path(self._tmp.name) / "tollappeal.sqlite3")
        load_tol_baseline_seed(self.store.connection)
        self.lex = AppealLaneLexiconService(self.store.connection)
        self.cat = AppealLaneCatalogService(self.store.connection)
        self.rest = AppealLaneRestrictionService(self.store.connection)
        self.recall = AppealLaneRecallService()
        self.tel = AppealLaneTelemetryService(self.store.connection)
        self.ranker = AppealLaneRankerService(self.store.connection)
        self.audit = AppealLaneAuditService(self.store.connection)

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def _issue(self, at: str = "2026-12-02T10:00:00Z"):
        items = self.cat.list_tol_items()
        parsed = self.lex.parse_tol_request("活鱼水车申诉 水产", at)
        vis = self.rest.evaluate_tol_items(items, at, None)
        rec = self.recall.retrieve_tol_candidates(parsed, items, vis, "华东主线")
        bundle = self.tel.resolve_tol_bundle(items, at, tol_region="华东主线")
        plan = self.ranker.rank_tol_candidates(
            rec, items, bundle, 5, "driver-8821", "green_entry", at, tol_region="华东主线"
        )
        return self.audit.issue_tol_receipt(
            parsed, vis, plan, self.cat.current_tol_cat_gen(), bundle.tol_tel_gen, at
        )

    def test_breaker_trip_and_reset_invalidate_stale_receipt(self) -> None:
        slip = self._issue()
        self.assertTrue(self.audit.verify_tol_receipt(slip.tol_receipt_id).tol_valid)
        self.ranker.trip_tol_breaker("MANUAL_REGION_TRIP", "2026-12-02T10:20:00Z", tol_region="华东主线")
        chk_trip = self.audit.verify_tol_receipt(slip.tol_receipt_id)
        self.assertFalse(chk_trip.tol_valid)
        self.assertIn("restriction", chk_trip.tol_mismatched)
        # 复位（切回对照恢复）同样推进 restriction 世代，旧回执依旧失效。
        self.ranker.reset_tol_breaker("2026-12-02T10:25:00Z", tol_region="华东主线")
        chk_reset = self.audit.verify_tol_receipt(slip.tol_receipt_id)
        self.assertFalse(chk_reset.tol_valid)
        self.assertIn("restriction", chk_reset.tol_mismatched)

    def test_policy_halt_invalidates_stale_receipt(self) -> None:
        slip = self._issue()
        self.rest.set_tol_restriction(
            {
                "item_id": "TOL-1102",
                "reason": "POLICY_HALT_TREATMENT_LANE",
                "win_start": "2026-01-01T00:00:00Z",
                "win_end": "2027-01-01T00:00:00Z",
                "suspended": True,
            },
            "2026-12-02T10:30:00Z",
        )
        chk = self.audit.verify_tol_receipt(slip.tol_receipt_id)
        self.assertFalse(chk.tol_valid)
        self.assertIn("restriction", chk.tol_mismatched)


if __name__ == "__main__":
    unittest.main()
