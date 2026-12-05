"""M8 review_adjudicator 单元测试：炮制剂量上限与先煎核对、三级裁决、规则变更重算与审方单留痕。"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from herb_term_search.cli import build_runtime
from herb_term_search.conflict_resolver.service import ConflictResolverService
from herb_term_search.core.pharmacopoeia_store import PharmacopoeiaStore
from herb_term_search.dispense_audit.service import DispenseAuditService
from herb_term_search.dosage_parser.service import DosageParserService
from herb_term_search.fallback_router.service import FallbackRouterService
from herb_term_search.materia_dict.service import MateriaDictService
from herb_term_search.release_window.service import ReleaseWindowService
from herb_term_search.review_adjudicator.adjudicator import DosageReviewAdjudicator
from herb_term_search.review_adjudicator.contracts import ReviewRule
from herb_term_search.review_adjudicator.service import ReviewAdjudicatorService
from herb_term_search.script_cleaner.service import ScriptCleanerService
from herb_term_search.server import dispatch_request

SAMPLE_DIR = Path(__file__).resolve().parents[1] / "sample_data"


class TestReviewAdjudicator(unittest.TestCase):
    """全栈装配：与查询入口相同的 M1~M8 链路，种子含审方规则包。"""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.store = PharmacopoeiaStore(Path(self.tmp.name) / "review.sqlite3")
        self.cleaner = ScriptCleanerService()
        self.materia = MateriaDictService(store=self.store, cleaner=self.cleaner)
        self.materia.load_catalog_file(SAMPLE_DIR / "pharmacopoeia_catalog.json")
        self.window = ReleaseWindowService(store=self.store)
        self.window.load_schedule_file(SAMPLE_DIR / "revision_rollout_schedule.json")
        self.parser = DosageParserService(cleaner=self.cleaner, materia_dict=self.materia)
        self.resolver = ConflictResolverService(
            store=self.store,
            materia_dict=self.materia,
            release_window=self.window,
        )
        self.resolver.load_rules_file(SAMPLE_DIR / "conflict_rules_pack.json")
        self.review = ReviewAdjudicatorService(store=self.store)
        self.review.load_rules_file(SAMPLE_DIR / "review_rules_pack.json")
        self.window.activate_revision("CP-2020-R1")
        self.router = FallbackRouterService(
            store=self.store,
            dosage_parser=self.parser,
            conflict_resolver=self.resolver,
            release_window=self.window,
            materia_dict=self.materia,
            review_adjudicator=self.review,
        )
        self.audit = DispenseAuditService(
            store=self.store,
            router=self.router,
            release_window=self.window,
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _tighten_fuzi_limit(self, max_grams: float, basis: str) -> None:
        self.review.upsert_rule(
            ReviewRule(
                rule_id="RV-LIMIT-FUZI-ZHI",
                rule_kind="LIMIT",
                herb_code="CP010",
                canonical_name="附子",
                processing_method="制",
                max_grams=max_grams,
                require_pre_decoct=True,
                basis=basis,
                revision_scope="ALL",
                priority=100,
            )
        )

    def test_toxic_overdose_beyond_exemption_blocked_never_normally_released(self) -> None:
        # 毒性饮片超限量且超特种配伍豁免上限(30g)：拦截，绝不正常放行
        decision, ticket = self.audit.execute_and_audit("黑顺片 40g（先煎）")
        self.assertEqual(decision.review_outcome, "REVIEW_BLOCK")
        self.assertEqual(decision.route_status, "ROUTE_BLOCKED_REVIEW")
        self.assertTrue(decision.intercepted)
        self.assertNotEqual(decision.route_status, "ROUTE_OK")

        sheet = decision.review_sheet
        assert sheet is not None
        self.assertEqual(sheet.final_canonical, "附子")
        self.assertEqual(sheet.final_method, "制")
        self.assertEqual(sheet.effective_max_grams, 15.0)
        dose_finding = [f for f in sheet.findings if f.check_kind == "DOSE_LIMIT"][0]
        self.assertEqual(dose_finding.status, "OVER_LIMIT")
        self.assertEqual(dose_finding.severity, "BLOCK")
        self.assertIn("药典", dose_finding.basis)
        self.assertEqual(dose_finding.actual_grams, 40.0)
        # 审方拦截不签发禁用别名拦截单，审方单留痕即可
        self.assertIsNone(ticket.intercept_order)
        assert ticket.review_sheet is not None
        self.assertEqual(ticket.review_sheet.outcome, "REVIEW_BLOCK")

    def test_toxic_overdose_with_compat_basis_goes_manual_not_blocked(self) -> None:
        # 毒性饮片超限量但特种配伍依据在案(≤30g)：不一刀切拦截，转人工复核
        decision, _ = self.audit.execute_and_audit("黑顺片 20g（先煎）")
        self.assertEqual(decision.review_outcome, "REVIEW_MANUAL")
        self.assertEqual(decision.route_status, "ROUTE_MANUAL_REVIEW")
        self.assertFalse(decision.intercepted)
        sheet = decision.review_sheet
        assert sheet is not None
        dose_finding = [f for f in sheet.findings if f.check_kind == "DOSE_LIMIT"][0]
        self.assertEqual(dose_finding.status, "EXEMPTED")
        self.assertEqual(dose_finding.rule_id, "RV-EXEMPT-FUZI-SINI")
        self.assertIn("四逆汤", dose_finding.basis)

    def test_non_toxic_overdose_with_compat_basis_released_with_basis_on_sheet(self) -> None:
        # 非毒性饮片超常规上限、特种配伍依据在案(≤60g)：放行并把依据留在审方单
        decision, ticket = self.audit.execute_and_audit("黄芪 45g")
        self.assertEqual(decision.review_outcome, "REVIEW_PASS")
        self.assertEqual(decision.route_status, "ROUTE_OK")
        sheet = decision.review_sheet
        assert sheet is not None
        dose_finding = [f for f in sheet.findings if f.check_kind == "DOSE_LIMIT"][0]
        self.assertEqual(dose_finding.status, "EXEMPTED")
        self.assertEqual(dose_finding.rule_id, "RV-EXEMPT-HUANGQI-BZYQT")
        self.assertIn("补中益气汤", dose_finding.basis)
        # 审方单随审计单持久化，可回查依据
        assert ticket.review_sheet is not None
        self.assertIn("补中益气汤", ticket.review_sheet.findings[0].basis)

    def test_non_toxic_overdose_beyond_exemption_goes_manual(self) -> None:
        # 非毒性饮片超常规上限且超豁免上限(60g)：转人工而非放行或仅提醒
        decision, _ = self.audit.execute_and_audit("黄芪 75g")
        self.assertEqual(decision.review_outcome, "REVIEW_MANUAL")
        self.assertEqual(decision.route_status, "ROUTE_MANUAL_REVIEW")
        sheet = decision.review_sheet
        assert sheet is not None
        dose_finding = [f for f in sheet.findings if f.check_kind == "DOSE_LIMIT"][0]
        self.assertEqual(dose_finding.status, "OVER_LIMIT")
        self.assertIn("豁免上限", dose_finding.detail)

    def test_toxic_missing_pre_decoct_not_normally_released(self) -> None:
        # 毒性饮片缺先煎嘱托：不得正常放行；补全嘱托后放行
        missing, _ = self.audit.execute_and_audit("黑顺片 9g")
        self.assertEqual(missing.review_outcome, "REVIEW_MANUAL")
        self.assertEqual(missing.route_status, "ROUTE_MANUAL_REVIEW")
        sheet = missing.review_sheet
        assert sheet is not None
        self.assertTrue(sheet.require_pre_decoct)
        self.assertFalse(sheet.has_pre_decoct)
        pre_finding = [f for f in sheet.findings if f.check_kind == "PRE_DECOCT"][0]
        self.assertEqual(pre_finding.status, "MISSING_PRE_DECOCT")

        with_note, _ = self.audit.execute_and_audit("黑顺片 9g（先煎）")
        self.assertEqual(with_note.review_outcome, "REVIEW_PASS")
        self.assertEqual(with_note.route_status, "ROUTE_OK")

    def test_mineral_missing_pre_decoct_goes_manual(self) -> None:
        # 矿物类饮片默认先煎：缺嘱托转人工，具备嘱托放行
        missing, _ = self.audit.execute_and_audit("煅龙骨 20g")
        self.assertEqual(missing.review_outcome, "REVIEW_MANUAL")
        with_note, _ = self.audit.execute_and_audit("煅龙骨 20g（先煎）")
        self.assertEqual(with_note.review_outcome, "REVIEW_PASS")
        self.assertEqual(with_note.route_status, "ROUTE_OK")

    def test_rule_change_invalidates_cache_and_recomputes_dose_conclusion(self) -> None:
        # 规则一改，剂量结论立即重算：陈旧缓存不再照旧放行；恢复规则后去向与基线一致
        query = "黑顺片 12g（先煎）"
        baseline = self.router.route_query(query)
        self.assertEqual(baseline.review_outcome, "REVIEW_PASS")
        self.assertEqual(baseline.route_status, "ROUTE_OK")
        cached = self.router.route_query(query)
        self.assertEqual(cached.cache_status, "CACHE_HIT")
        self.assertEqual(cached.review_outcome, "REVIEW_PASS")

        # 收紧制附子上限 15g -> 9g：指纹变化，陈旧剂量结论失效重算
        self._tighten_fuzi_limit(9.0, "（测试）制附子上限收紧至9g")
        tightened = self.router.route_query(query)
        self.assertEqual(tightened.cache_status, "INVALIDATED_RECOMPUTED")
        self.assertEqual(tightened.review_outcome, "REVIEW_MANUAL")
        self.assertEqual(tightened.route_status, "ROUTE_MANUAL_REVIEW")
        sheet = tightened.review_sheet
        assert sheet is not None
        self.assertEqual(sheet.effective_max_grams, 9.0)
        # 先煎核对依据取自收紧后的限量规则；剂量核对因豁免覆盖转人工并留痕配伍依据
        self.assertIn("收紧", sheet.findings[0].basis)
        dose_finding = [f for f in sheet.findings if f.check_kind == "DOSE_LIMIT"][0]
        self.assertEqual(dose_finding.status, "EXEMPTED")
        self.assertEqual(dose_finding.limit_grams, 9.0)
        self.assertEqual(dose_finding.rule_id, "RV-EXEMPT-FUZI-SINI")

        # 恢复 15g 上限：同一处方重算后去向与基线一致
        self._tighten_fuzi_limit(15.0, "《中国药典》2020年版附子项下：3~15g，须先煎")
        restored = self.router.route_query(query)
        self.assertEqual(restored.cache_status, "INVALIDATED_RECOMPUTED")
        self.assertEqual(restored.review_outcome, baseline.review_outcome)
        self.assertEqual(restored.route_status, baseline.route_status)

    def test_rewrite_and_method_correction_recompute_against_final_piece(self) -> None:
        # 改写后按最终饮片重算：木通改写为川木通，按川木通 6g 上限核对
        rewritten, _ = self.audit.execute_and_audit("木通 12g")
        self.assertEqual(rewritten.selected_canonical, "川木通")
        sheet = rewritten.review_sheet
        assert sheet is not None
        self.assertEqual(sheet.final_canonical, "川木通")
        self.assertEqual(sheet.effective_max_grams, 6.0)
        self.assertEqual(rewritten.review_outcome, "REVIEW_MANUAL")
        self.assertIn("6.0g", rewritten.dosage_note)

        # 工艺纠正后按最终饮片重算：生附子强制转制附子，按制附子规则核对并放行
        corrected, _ = self.audit.execute_and_audit("生附子 12g（先煎）")
        self.assertEqual(corrected.selected_method, "制")
        sheet2 = corrected.review_sheet
        assert sheet2 is not None
        self.assertEqual(sheet2.final_method, "制")
        self.assertEqual(sheet2.effective_max_grams, 15.0)
        self.assertEqual(corrected.review_outcome, "REVIEW_PASS")
        self.assertEqual(corrected.route_status, "ROUTE_OK")
        # 候选排序亦按最终饮片重算：首位候选即制附子
        self.assertEqual(corrected.candidates[0].canonical_herb, "附子")
        self.assertEqual(corrected.candidates[0].processing_method, "制")

    def test_same_prescription_recompute_consistent_disposition(self) -> None:
        # 同一处方无论缓存命中、失效重算还是旁路重算，去向恒一致
        query = "黑顺片 20g（先煎）"
        first = self.router.route_query(query, use_cache=False)
        second = self.router.route_query(query, use_cache=False)
        self.assertEqual(first.review_outcome, second.review_outcome)
        self.assertEqual(first.route_status, second.route_status)
        self.assertEqual(
            [f.to_dict() for f in (first.review_sheet.findings if first.review_sheet else [])],
            [f.to_dict() for f in (second.review_sheet.findings if second.review_sheet else [])],
        )
        cached_miss = self.router.route_query(query)
        cached_hit = self.router.route_query(query)
        self.assertEqual(cached_hit.cache_status, "CACHE_HIT")
        self.assertEqual(cached_miss.review_outcome, first.review_outcome)
        self.assertEqual(cached_hit.review_outcome, first.review_outcome)
        self.assertEqual(cached_hit.route_status, first.route_status)

    def test_review_sheet_retains_basis_and_original_dosage_fragment(self) -> None:
        # 审方单留痕：依据与原剂量片段（全角原文切片）随审计单持久化并可回查
        raw = "黑顺片 ４０ｇ（先煎）"
        decision, ticket = self.audit.execute_and_audit(raw)
        sheet = decision.review_sheet
        assert sheet is not None
        self.assertEqual(sheet.dosage_orig_text, "４０ｇ")
        s_idx, e_idx = sheet.dosage_orig_span
        self.assertEqual(raw[s_idx:e_idx], "４０ｇ")
        self.assertTrue(all(f.basis for f in sheet.findings))

        assert ticket.review_sheet is not None
        self.assertEqual(ticket.review_sheet.dosage_orig_text, "４０ｇ")
        fetched = self.audit.list_audit_tickets(limit=5)
        self.assertEqual(len(fetched), 1)
        restored_sheet = fetched[0].review_sheet
        assert restored_sheet is not None
        self.assertEqual(restored_sheet.outcome, "REVIEW_BLOCK")
        self.assertEqual(restored_sheet.dosage_orig_text, "４０ｇ")
        dose_finding = [f for f in restored_sheet.findings if f.check_kind == "DOSE_LIMIT"][0]
        self.assertIn("药典", dose_finding.basis)

    def test_rule_order_invariance_in_pure_adjudicator(self) -> None:
        # 规则顺序打乱，裁决结果恒定（与 M5 顺序无关主题一致）
        rules = self.review.list_rules()
        entry = next(e for e in self.materia.list_entries() if e.canonical_name == "附子")
        adjudicator = DosageReviewAdjudicator()
        kwargs = dict(
            entry=entry,
            method="制",
            dosage_grams=20.0,
            dosage_orig_text="20g",
            dosage_orig_span=(4, 7),
            decocting_notes=("先煎",),
            active_revision_id="CP-2020-R1",
        )
        sheet_a = adjudicator.adjudicate(rules=rules, **kwargs)
        sheet_b = adjudicator.adjudicate(rules=tuple(reversed(rules)), **kwargs)
        self.assertEqual(sheet_a.to_dict(), sheet_b.to_dict())
        self.assertEqual(sheet_a.outcome, "REVIEW_MANUAL")

    def test_http_review_rule_upsert_propagates_recompute(self) -> None:
        runtime = build_runtime(
            db_path=Path(self.tmp.name) / "http.sqlite3",
            sample_dir=SAMPLE_DIR,
        )
        code, q1 = dispatch_request(
            runtime, "POST", "/api/query", json.dumps({"query": "黑顺片 12g（先煎）"}).encode("utf-8")
        )
        self.assertEqual(code, 200)
        self.assertEqual(q1["decision"]["review_outcome"], "REVIEW_PASS")

        code, upsert = dispatch_request(
            runtime,
            "POST",
            "/api/review-rules",
            json.dumps(
                {
                    "rule_id": "RV-LIMIT-FUZI-ZHI",
                    "rule_kind": "LIMIT",
                    "herb_code": "CP010",
                    "canonical_name": "附子",
                    "processing_method": "制",
                    "max_grams": 9.0,
                    "require_pre_decoct": True,
                    "basis": "（测试）制附子上限收紧至9g",
                    "priority": 100,
                }
            ).encode("utf-8"),
        )
        self.assertEqual(code, 200)
        self.assertGreaterEqual(upsert["invalidated_cache_rows"], 1)

        code, q2 = dispatch_request(
            runtime, "POST", "/api/query", json.dumps({"query": "黑顺片 12g（先煎）"}).encode("utf-8")
        )
        self.assertEqual(code, 200)
        self.assertEqual(q2["decision"]["cache_status"], "INVALIDATED_RECOMPUTED")
        self.assertEqual(q2["decision"]["review_outcome"], "REVIEW_MANUAL")
        self.assertEqual(q2["ticket"]["review_sheet"]["effective_max_grams"], 9.0)

        code, rules_resp = dispatch_request(runtime, "GET", "/api/review-rules")
        self.assertEqual(code, 200)
        rule_ids = {r["rule_id"] for r in rules_resp["rules"]}
        self.assertIn("RV-LIMIT-FUZI-ZHI", rule_ids)
        self.assertIn("RV-EXEMPT-FUZI-SINI", rule_ids)

        code_400, _ = dispatch_request(
            runtime, "POST", "/api/review-rules", json.dumps({"rule_id": "X"}).encode("utf-8")
        )
        self.assertEqual(code_400, 400)


if __name__ == "__main__":
    unittest.main()
