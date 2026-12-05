"""M8 审方裁决模块契约定义：限量/配伍依据规则、核对发现与审方单。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

# 审方三级去向：放行 / 转人工 / 拦截
REVIEW_PASS = "REVIEW_PASS"
REVIEW_MANUAL = "REVIEW_MANUAL"
REVIEW_BLOCK = "REVIEW_BLOCK"

# 审方规则类型：LIMIT = 炮制剂量上限/先煎要求；EXEMPTION = 特种配伍豁免依据
RULE_KIND_LIMIT = "LIMIT"
RULE_KIND_EXEMPTION = "EXEMPTION"

# 核对发现严重度全序（用于多发现汇聚取最严去向）
SEVERITY_ORDER: dict[str, int] = {"PASS": 0, "MANUAL": 1, "BLOCK": 2}


@dataclass(frozen=True)
class ReviewRule:
    """审方规则：某饮片某炮制规格的剂量上限/先煎要求，或特种配伍豁免依据。"""

    rule_id: str
    rule_kind: str  # "LIMIT" | "EXEMPTION"
    herb_code: str = ""
    canonical_name: str = ""
    processing_method: str = ""  # 空串 = 该饮片全部炮制规格
    max_grams: float | None = None  # LIMIT：炮制剂量上限（克）
    require_pre_decoct: bool = False  # LIMIT：是否强制先煎
    exemption_max_grams: float | None = None  # EXEMPTION：特种配伍豁免上限（克）
    basis: str = ""  # 依据文本（药典条目/配伍备案），审方单留痕用
    revision_scope: str = "ALL"
    priority: int = 0
    enabled: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "rule_kind": self.rule_kind,
            "herb_code": self.herb_code,
            "canonical_name": self.canonical_name,
            "processing_method": self.processing_method,
            "max_grams": self.max_grams,
            "require_pre_decoct": self.require_pre_decoct,
            "exemption_max_grams": self.exemption_max_grams,
            "basis": self.basis,
            "revision_scope": self.revision_scope,
            "priority": self.priority,
            "enabled": self.enabled,
        }


@dataclass(frozen=True)
class ReviewFinding:
    """单项核对发现：剂量上限或先煎要求的核对结论与依据。"""

    check_kind: str  # "DOSE_LIMIT" | "PRE_DECOCT"
    status: str  # "OK" | "OVER_LIMIT" | "EXEMPTED" | "MISSING_PRE_DECOCT" | "NO_DOSAGE"
    severity: str  # "PASS" | "MANUAL" | "BLOCK"（该发现单独导致的最严去向）
    basis: str  # 裁决依据（规则 basis 或药典默认范围说明）
    rule_id: str = ""
    limit_grams: float | None = None
    actual_grams: float | None = None
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "check_kind": self.check_kind,
            "status": self.status,
            "severity": self.severity,
            "basis": self.basis,
            "rule_id": self.rule_id,
            "limit_grams": self.limit_grams,
            "actual_grams": self.actual_grams,
            "detail": self.detail,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ReviewFinding":
        return cls(
            check_kind=data["check_kind"],
            status=data["status"],
            severity=data["severity"],
            basis=data.get("basis", ""),
            rule_id=data.get("rule_id", ""),
            limit_grams=data.get("limit_grams"),
            actual_grams=data.get("actual_grams"),
            detail=data.get("detail", ""),
        )


@dataclass(frozen=True)
class ReviewSheet:
    """审方单：按最终饮片重算的剂量/先煎核对结论，留痕依据与原剂量片段。"""

    outcome: str  # REVIEW_PASS | REVIEW_MANUAL | REVIEW_BLOCK
    final_canonical: str
    final_method: str
    toxic: bool
    dosage_grams: float | None
    dosage_orig_text: str  # 原处方剂量片段（原文切片，如全角“４０ｇ”）
    dosage_orig_span: tuple[int, int]
    effective_max_grams: float | None
    require_pre_decoct: bool
    has_pre_decoct: bool
    findings: tuple[ReviewFinding, ...] = field(default_factory=tuple)
    revision_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "outcome": self.outcome,
            "final_canonical": self.final_canonical,
            "final_method": self.final_method,
            "toxic": self.toxic,
            "dosage_grams": self.dosage_grams,
            "dosage_orig_text": self.dosage_orig_text,
            "dosage_orig_span": list(self.dosage_orig_span),
            "effective_max_grams": self.effective_max_grams,
            "require_pre_decoct": self.require_pre_decoct,
            "has_pre_decoct": self.has_pre_decoct,
            "findings": [f.to_dict() for f in self.findings],
            "revision_id": self.revision_id,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ReviewSheet":
        span = data.get("dosage_orig_span", [0, 0])
        return cls(
            outcome=data["outcome"],
            final_canonical=data["final_canonical"],
            final_method=data["final_method"],
            toxic=bool(data["toxic"]),
            dosage_grams=data.get("dosage_grams"),
            dosage_orig_text=data.get("dosage_orig_text", ""),
            dosage_orig_span=(int(span[0]), int(span[1])),
            effective_max_grams=data.get("effective_max_grams"),
            require_pre_decoct=bool(data["require_pre_decoct"]),
            has_pre_decoct=bool(data["has_pre_decoct"]),
            findings=tuple(ReviewFinding.from_dict(f) for f in data.get("findings", [])),
            revision_id=data.get("revision_id", ""),
        )
