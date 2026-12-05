"""M8 审方裁决服务门面：审方规则 SQLite 持久化 + 版本指纹传播 + 确定性裁决。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Sequence

from herb_term_search.core.pharmacopoeia_store import PharmacopoeiaStore
from herb_term_search.materia_dict.contracts import MateriaEntry
from herb_term_search.review_adjudicator.adjudicator import DosageReviewAdjudicator
from herb_term_search.review_adjudicator.contracts import (
    RULE_KIND_EXEMPTION,
    RULE_KIND_LIMIT,
    ReviewRule,
    ReviewSheet,
)

_VALID_RULE_KINDS = {RULE_KIND_LIMIT, RULE_KIND_EXEMPTION}


class ReviewAdjudicatorService:
    """审方规则读写与剂量/先煎核对服务。

    规则写入与词典换版共用 ``bump_state_generation``：规则一改，状态指纹即变，
    陈旧改写缓存（含旧剂量结论）同事务失效，下一查询按新规则重算。
    """

    def __init__(self, store: PharmacopoeiaStore) -> None:
        self._store = store
        self._adjudicator = DosageReviewAdjudicator()

    def load_rules_file(self, rules_path: str | Path) -> int:
        payload = json.loads(Path(rules_path).read_text(encoding="utf-8"))
        rules = payload.get("rules", [])
        count = 0
        with self._store.transaction() as conn:
            for item in rules:
                self._insert_rule(conn, self._rule_from_payload(item))
                count += 1
            self._store.bump_state_generation(conn)
        return count

    def upsert_rule(self, rule: ReviewRule) -> tuple[int, str, int]:
        if rule.rule_kind not in _VALID_RULE_KINDS:
            raise ValueError(f"Invalid review rule kind: {rule.rule_kind}")
        with self._store.transaction() as conn:
            self._insert_rule(conn, rule)
            return self._store.bump_state_generation(conn)

    def _insert_rule(self, conn, rule: ReviewRule) -> None:  # noqa: ANN001 - sqlite3.Connection 由事务注入
        conn.execute(
            """
            INSERT OR REPLACE INTO review_rules(
                rule_id, rule_kind, herb_code, canonical_name, processing_method,
                max_grams, require_pre_decoct, exemption_max_grams,
                basis, revision_scope, priority, enabled
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                rule.rule_id,
                rule.rule_kind,
                rule.herb_code,
                rule.canonical_name,
                rule.processing_method,
                rule.max_grams,
                1 if rule.require_pre_decoct else 0,
                rule.exemption_max_grams,
                rule.basis,
                rule.revision_scope,
                int(rule.priority),
                1 if rule.enabled else 0,
            ),
        )

    @staticmethod
    def _rule_from_payload(item: dict) -> ReviewRule:
        return ReviewRule(
            rule_id=item["rule_id"],
            rule_kind=item.get("rule_kind", RULE_KIND_LIMIT),
            herb_code=item.get("herb_code", ""),
            canonical_name=item.get("canonical_name", ""),
            processing_method=item.get("processing_method", ""),
            max_grams=(float(item["max_grams"]) if item.get("max_grams") is not None else None),
            require_pre_decoct=bool(item.get("require_pre_decoct", False)),
            exemption_max_grams=(
                float(item["exemption_max_grams"]) if item.get("exemption_max_grams") is not None else None
            ),
            basis=item.get("basis", ""),
            revision_scope=item.get("revision_scope", "ALL"),
            priority=int(item.get("priority", 0)),
            enabled=bool(item.get("enabled", True)),
        )

    def list_rules(self) -> list[ReviewRule]:
        with self._store.transaction() as conn:
            rows = conn.execute(
                "SELECT * FROM review_rules ORDER BY rule_id ASC"
            ).fetchall()
        return [
            ReviewRule(
                rule_id=row["rule_id"],
                rule_kind=row["rule_kind"],
                herb_code=row["herb_code"],
                canonical_name=row["canonical_name"],
                processing_method=row["processing_method"],
                max_grams=row["max_grams"],
                require_pre_decoct=bool(row["require_pre_decoct"]),
                exemption_max_grams=row["exemption_max_grams"],
                basis=row["basis"],
                revision_scope=row["revision_scope"],
                priority=int(row["priority"]),
                enabled=bool(row["enabled"]),
            )
            for row in rows
        ]

    def adjudicate(
        self,
        *,
        entry: MateriaEntry,
        method: str,
        dosage_grams: float | None,
        dosage_orig_text: str,
        dosage_orig_span: tuple[int, int],
        decocting_notes: Sequence[str],
        active_revision_id: str,
    ) -> ReviewSheet:
        """按最终饮片核对剂量上限与先煎要求，输出确定性审方单。"""
        return self._adjudicator.adjudicate(
            entry=entry,
            method=method,
            dosage_grams=dosage_grams,
            dosage_orig_text=dosage_orig_text,
            dosage_orig_span=dosage_orig_span,
            decocting_notes=decocting_notes,
            rules=self.list_rules(),
            active_revision_id=active_revision_id,
        )
