"""审方三级裁决纯函数引擎：按毒性、配伍依据与嘱托确定性裁定放行/转人工/拦截。

设计要点：
- 裁决是纯函数：最终饮片 + 剂量 + 嘱托 + 规则集 + 版本 → 唯一审方单，
  同一处方无论何时重算，去向恒一致（规则顺序无关）。
- 超量不一刀切拦截（特种配伍有备案依据可放行/转人工），也不仅作提醒
  （毒性饮片超量或缺先煎绝无正常放行）。
"""

from __future__ import annotations

from typing import Sequence

from herb_term_search.materia_dict.contracts import MateriaEntry
from herb_term_search.review_adjudicator.contracts import (
    REVIEW_BLOCK,
    REVIEW_MANUAL,
    REVIEW_PASS,
    RULE_KIND_EXEMPTION,
    RULE_KIND_LIMIT,
    SEVERITY_ORDER,
    ReviewFinding,
    ReviewRule,
    ReviewSheet,
)

# 默认要求先煎的药材基原部位（矿物/介壳类质地坚硬，须先煎出有效成分）
PRE_DECOCT_DEFAULT_PARTS: frozenset[str] = frozenset({"mineral", "shell"})

PRE_DECOCT_KEYWORD = "先煎"


def rule_matches_revision(revision_scope: str, active_revision_id: str) -> bool:
    if not revision_scope or revision_scope == "ALL":
        return True
    return revision_scope == active_revision_id


def rule_matches_entry(rule: ReviewRule, entry: MateriaEntry, method: str, active_revision_id: str) -> bool:
    """规则与最终饮片（正名/编码 + 炮制规格）及当前版本的确定性匹配。"""
    if not rule.enabled:
        return False
    if not rule_matches_revision(rule.revision_scope, active_revision_id):
        return False
    if rule.herb_code or rule.canonical_name:
        herb_ok = rule.herb_code == entry.herb_code or (
            bool(rule.canonical_name) and rule.canonical_name == entry.canonical_name
        )
        if not herb_ok:
            return False
    if rule.processing_method and rule.processing_method != method:
        return False
    return True


def select_limit_rule(
    rules: Sequence[ReviewRule],
    entry: MateriaEntry,
    method: str,
    active_revision_id: str,
) -> ReviewRule | None:
    """限量规则按 (-优先级, rule_id) 全序取优胜，输入顺序无论如何打乱结果恒定。"""
    matched = [
        r
        for r in rules
        if r.rule_kind == RULE_KIND_LIMIT and rule_matches_entry(r, entry, method, active_revision_id)
    ]
    if not matched:
        return None
    return sorted(matched, key=lambda r: (-int(r.priority), r.rule_id))[0]


def select_exemption_rule(
    rules: Sequence[ReviewRule],
    entry: MateriaEntry,
    method: str,
    active_revision_id: str,
) -> ReviewRule | None:
    """配伍豁免规则取豁免上限最高者（并列时 -优先级、rule_id 裁决），确定性可复算。"""
    matched = [
        r
        for r in rules
        if r.rule_kind == RULE_KIND_EXEMPTION
        and r.exemption_max_grams is not None
        and rule_matches_entry(r, entry, method, active_revision_id)
    ]
    if not matched:
        return None
    return sorted(
        matched,
        key=lambda r: (-float(r.exemption_max_grams), -int(r.priority), r.rule_id),
    )[0]


class DosageReviewAdjudicator:
    """炮制剂量上限与先煎要求核对器：输出带依据与原剂量片段的审方单。"""

    def adjudicate(
        self,
        *,
        entry: MateriaEntry,
        method: str,
        dosage_grams: float | None,
        dosage_orig_text: str,
        dosage_orig_span: tuple[int, int],
        decocting_notes: Sequence[str],
        rules: Sequence[ReviewRule],
        active_revision_id: str,
    ) -> ReviewSheet:
        limit_rule = select_limit_rule(rules, entry, method, active_revision_id)
        exemption_rule = select_exemption_rule(rules, entry, method, active_revision_id)

        # 有效剂量上限：限量规则优先，缺省回落药典词条常规上限
        if limit_rule is not None and limit_rule.max_grams is not None:
            effective_max = float(limit_rule.max_grams)
            limit_basis = limit_rule.basis or f"审方规则{limit_rule.rule_id}核定上限"
            limit_rule_id = limit_rule.rule_id
        else:
            effective_max = float(entry.max_grams)
            limit_basis = f"药典常规剂量范围[{entry.min_grams}g, {entry.max_grams}g]"
            limit_rule_id = ""

        # 先煎要求：毒性饮片、矿物/介壳类默认先煎；限量规则可追加强制先煎
        require_pre = (
            bool(entry.toxic_raw)
            or entry.plant_part in PRE_DECOCT_DEFAULT_PARTS
            or bool(limit_rule.require_pre_decoct if limit_rule else False)
        )
        has_pre = PRE_DECOCT_KEYWORD in tuple(decocting_notes)
        if limit_rule is not None and limit_rule.require_pre_decoct and limit_rule.basis:
            pre_basis = limit_rule.basis
            pre_rule_id = limit_rule.rule_id
        elif entry.toxic_raw:
            pre_basis = "毒性饮片须先煎减毒（药典通则），缺先煎嘱托不得直接放行"
            pre_rule_id = limit_rule_id
        else:
            pre_basis = "矿物/介壳类饮片质地坚硬，须先煎出有效成分（药典通则）"
            pre_rule_id = limit_rule_id

        findings: list[ReviewFinding] = []

        # 1) 先煎嘱托核对
        if require_pre:
            if has_pre:
                findings.append(
                    ReviewFinding(
                        check_kind="PRE_DECOCT",
                        status="OK",
                        severity="PASS",
                        basis=pre_basis,
                        rule_id=pre_rule_id,
                        detail="嘱托含先煎，满足先煎要求",
                    )
                )
            else:
                findings.append(
                    ReviewFinding(
                        check_kind="PRE_DECOCT",
                        status="MISSING_PRE_DECOCT",
                        severity="MANUAL",
                        basis=pre_basis,
                        rule_id=pre_rule_id,
                        detail="缺少先煎嘱托，不得正常放行，转人工与医师确认煎煮嘱托",
                    )
                )

        # 2) 炮制剂量上限核对（按最终饮片重算）
        if dosage_grams is None:
            findings.append(
                ReviewFinding(
                    check_kind="DOSE_LIMIT",
                    status="NO_DOSAGE",
                    severity="PASS",
                    basis="未解析到剂量表达式，跳过剂量上限核对",
                )
            )
        elif dosage_grams <= effective_max:
            findings.append(
                ReviewFinding(
                    check_kind="DOSE_LIMIT",
                    status="OK",
                    severity="PASS",
                    basis=limit_basis,
                    rule_id=limit_rule_id,
                    limit_grams=effective_max,
                    actual_grams=dosage_grams,
                    detail=f"剂量{dosage_grams}g未超上限{effective_max}g",
                )
            )
        elif exemption_rule is not None and dosage_grams <= float(exemption_rule.exemption_max_grams):
            # 超限量但特种配伍备案依据覆盖：不一刀切拦截
            if entry.toxic_raw:
                severity = "MANUAL"
                detail = (
                    f"毒性饮片超限量{effective_max}g，特种配伍依据在案"
                    f"（≤{exemption_rule.exemption_max_grams}g），不得自动放行，转人工复核"
                )
            else:
                severity = "PASS"
                detail = (
                    f"超常规上限{effective_max}g，特种配伍依据在案"
                    f"（≤{exemption_rule.exemption_max_grams}g），放行并留痕依据"
                )
            findings.append(
                ReviewFinding(
                    check_kind="DOSE_LIMIT",
                    status="EXEMPTED",
                    severity=severity,
                    basis=exemption_rule.basis or f"特种配伍备案{exemption_rule.rule_id}",
                    rule_id=exemption_rule.rule_id,
                    limit_grams=effective_max,
                    actual_grams=dosage_grams,
                    detail=detail,
                )
            )
        else:
            # 超限量且无配伍依据覆盖：毒性拦截，非毒性转人工（不仅作提醒）
            exceeded_exemption = exemption_rule is not None
            if entry.toxic_raw:
                severity = "BLOCK"
                detail = f"毒性饮片超限量{effective_max}g且无配伍依据覆盖，拦截退回医师"
            else:
                severity = "MANUAL"
                detail = f"超常规上限{effective_max}g且无配伍依据，转人工审方"
            if exceeded_exemption:
                detail += f"；已超特种配伍豁免上限({exemption_rule.exemption_max_grams}g)"
            findings.append(
                ReviewFinding(
                    check_kind="DOSE_LIMIT",
                    status="OVER_LIMIT",
                    severity=severity,
                    basis=limit_basis,
                    rule_id=limit_rule_id,
                    limit_grams=effective_max,
                    actual_grams=dosage_grams,
                    detail=detail,
                )
            )

        worst = max((SEVERITY_ORDER.get(f.severity, 0) for f in findings), default=0)
        outcome = {0: REVIEW_PASS, 1: REVIEW_MANUAL, 2: REVIEW_BLOCK}[worst]

        return ReviewSheet(
            outcome=outcome,
            final_canonical=entry.canonical_name,
            final_method=method,
            toxic=bool(entry.toxic_raw),
            dosage_grams=dosage_grams,
            dosage_orig_text=dosage_orig_text,
            dosage_orig_span=dosage_orig_span,
            effective_max_grams=effective_max,
            require_pre_decoct=require_pre,
            has_pre_decoct=has_pre,
            findings=tuple(findings),
            revision_id=active_revision_id,
        )
