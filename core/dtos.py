from typing import List, Optional, Dict, Any
from pydantic import BaseModel, Field

class CanonicalExtractionDTO(BaseModel):
    schema_version: int = Field(default=1, description="Schema version of the DTO")
    statement: str = Field(..., description="The raw statement or name of the entity extracted from the text.")
    verb: Optional[str] = Field(None, description="The primary action verb associated with the statement, if any.")
    owner: Optional[str] = Field(None, description="The owner, assignee, or responsible party for this item.")
    due_date: Optional[str] = Field(None, description="The deadline or date associated with this item (YYYY-MM-DD or descriptive text).")
    blocks: List[str] = Field(default_factory=list, description="List of milestone names or deliverables that this item is blocking or delaying.")
    confidence: float = Field(default=1.0, description="Confidence score from the extraction.")
    source_document_id: Optional[int] = Field(None, description="The ID of the document from which this was extracted.")
    source_sentence: Optional[str] = Field(None, description="The exact sentence from the source document.")


class WorkItemUIDTO(BaseModel):
    id: Optional[int] = None
    candidate_id: str
    name: str
    item_name: Optional[str] = None
    description: Optional[str] = None
    scope_type: str = "IN_SCOPE"
    phase: Optional[str] = None
    target_phase: Optional[str] = None
    assigned_phase: Optional[str] = None
    record_type: Optional[str] = "Scope Item"
    record_category: Optional[str] = "PROJECT_WORK"
    work_item_eligible: bool = True
    umbrella: bool = False
    complexity: Optional[str] = "MEDIUM"
    complexity_level: Optional[str] = "MEDIUM"
    effort_dev_weeks: Optional[float] = 0.65
    estimated_effort_dev_weeks: Optional[float] = 0.65
    estimated_duration_working_days: Optional[int] = 5
    predicted_start_date: Optional[str] = None
    predicted_deadline: Optional[str] = None
    date_provenance: Optional[str] = "AI_ESTIMATED"
    deadline_type: Optional[str] = "AI_ESTIMATED"
    confidence: Optional[float] = 0.85
    confidence_score: Optional[float] = 0.85
    estimation_basis: Optional[str] = None
    schedule_status: Optional[str] = "ON_TRACK"
    source_locator: Optional[str] = None
    source_section: Optional[str] = None
    source_quotation: Optional[str] = None
    evidence_text: Optional[str] = None
    scope_item_normalized: Optional[str] = None
    dependencies: List[Any] = Field(default_factory=list)
    dependency_ids: List[Any] = Field(default_factory=list)
    parent_work_package_id: Optional[str] = None


class ContractUIDTO(BaseModel):
    contract_start_date: Optional[str] = None
    contract_end_date: Optional[str] = None
    production_support_end_date: Optional[str] = None
    project_duration_weeks: Optional[float] = None
    duration_cross_validation: Optional[Dict[str, Any]] = None
    support_period_warning: Optional[str] = None
    milestone_validation: Optional[Dict[str, Any]] = None
    date_evidence: List[Dict[str, Any]] = Field(default_factory=list)


class BaselineUIDTO(BaseModel):
    id: Optional[int] = None
    project_id: int
    version: int = 1
    status: str = "DRAFT"
    artifact_status: str = "READY"
    readiness_status: str = "READY"
    approved_by: Optional[str] = None
    approved_at: Optional[str] = None
    created_at: Optional[str] = None
    source_document_id: Optional[int] = None
    summary: Dict[str, Any] = Field(default_factory=dict)
    contract: Dict[str, Any] = Field(default_factory=dict)
    hitl_conflict: Optional[Dict[str, Any]] = None
    requires_hitl: bool = False
    project_phases: List[Dict[str, Any]] = Field(default_factory=list)
    work_packages: List[Dict[str, Any]] = Field(default_factory=list)
    work_items: List[Dict[str, Any]] = Field(default_factory=list)
    scope_items: List[Dict[str, Any]] = Field(default_factory=list)
    payment_milestones: List[Dict[str, Any]] = Field(default_factory=list)
    milestones: List[Dict[str, Any]] = Field(default_factory=list)
    customer_dependencies: List[Dict[str, Any]] = Field(default_factory=list)
    commitments: List[Dict[str, Any]] = Field(default_factory=list)
    out_of_scope: List[Dict[str, Any]] = Field(default_factory=list)
    out_of_scope_items: List[Dict[str, Any]] = Field(default_factory=list)
    pending_review: List[Dict[str, Any]] = Field(default_factory=list)
    pending_review_items: List[Dict[str, Any]] = Field(default_factory=list)
    database_persistence: Optional[Dict[str, Any]] = None


def to_lean_baseline_ui_dto(raw_artifact: Dict[str, Any], project_id: int = 0) -> Dict[str, Any]:
    """
    Transforms the full internal Step 10 audit artifact into a lean UI DTO:
    - Strips internal debug fields (claims_evidence, evidence_spans, window_id, text_offset, etc.)
    - Removes duplicate top-level contract_dates and nested warning duplication
    - Retains ALL evidence fields on in-scope work items for UI 'AI Extraction Details' fidelity
    - Populates both work_items and scope_items for frontend compatibility
    """
    if not isinstance(raw_artifact, dict):
        return {}

    # Extract single cleaned contract object
    raw_contract = raw_artifact.get("contract") or raw_artifact.get("contract_dates") or {}
    clean_contract = {
        "contract_start_date": raw_contract.get("contract_start_date"),
        "contract_end_date": raw_contract.get("contract_end_date"),
        "production_support_end_date": raw_contract.get("production_support_end_date"),
        "project_duration_weeks": raw_contract.get("project_duration_weeks"),
        "duration_cross_validation": raw_contract.get("duration_cross_validation"),
        "support_period_warning": raw_contract.get("support_period_warning"),
        "milestone_validation": raw_contract.get("milestone_validation"),
        "date_evidence": raw_contract.get("date_evidence") or [],
    }

    # Clean in-scope work items, preserving full evidence
    raw_items = raw_artifact.get("work_items") or raw_artifact.get("scope_items") or []
    cleaned_work_items: List[Dict[str, Any]] = []
    for it in raw_items:
        # Exclude pure non-work / governance clauses from effort-bearing work items
        if it.get("record_category") in ("ROLES_REGISTER", "GOVERNANCE", "GOVERNANCE_OBLIGATION", "CONTEXTUAL_INFORMATION"):
            continue
        if it.get("role") in ("CONTEXT", "CLIENT_DUTY") and not it.get("work_item_eligible"):
            continue

        cid = it.get("candidate_id") or f"cand_{len(cleaned_work_items)+1:03d}"
        name = it.get("name") or it.get("item_name") or "Work Item"
        desc = it.get("description") or name
        source_q = it.get("source_quotation") or it.get("exact_source_quotation") or it.get("raw_text") or desc
        ev_t = it.get("evidence_text") or source_q
        sec = it.get("source_section") or it.get("section") or "Scope of Services"
        loc = it.get("source_locator") or "contract_text"
        comp = it.get("complexity") or it.get("complexity_level") or "MEDIUM"
        effort = float(it.get("effort_dev_weeks") or it.get("estimated_effort_dev_weeks") or it.get("estimated_effort") or 0.65)
        conf = float(it.get("confidence") or it.get("confidence_score") or it.get("deadline_confidence") or 0.85)

        clean_item = {
            "id": it.get("id"),
            "candidate_id": cid,
            "name": name,
            "item_name": name,
            "description": desc,
            "evidence_text": ev_t,
            "source_section": sec,
            "source_locator": loc,
            "source_quotation": source_q,
            "scope_type": "IN_SCOPE",
            "phase": it.get("phase") or "BUILD",
            "target_phase": it.get("target_phase") or it.get("phase") or "BUILD",
            "assigned_phase": it.get("assigned_phase") or it.get("phase") or "BUILD",
            "record_type": it.get("record_type") or "Scope Item",
            "record_category": it.get("record_category") or "PROJECT_WORK",
            "work_item_eligible": True,
            "umbrella": bool(it.get("umbrella")),
            "complexity": comp,
            "complexity_level": comp,
            "effort_dev_weeks": effort,
            "estimated_effort_dev_weeks": effort,
            "estimated_duration_working_days": it.get("estimated_duration_working_days") or max(1, round(effort * 5)),
            "predicted_start_date": it.get("predicted_start_date") or it.get("estimated_start_date"),
            "predicted_deadline": it.get("predicted_deadline") or it.get("estimated_deadline"),
            "deadline": it.get("deadline") or it.get("predicted_deadline") or it.get("estimated_deadline"),
            "deadline_normalized": it.get("deadline_normalized") or it.get("predicted_deadline") or it.get("estimated_deadline"),
            "date_provenance": it.get("date_provenance") or "AI_ESTIMATED",
            "deadline_type": it.get("deadline_type") or "AI_ESTIMATED",
            "confidence": conf,
            "confidence_score": conf,
            "estimation_basis": it.get("estimation_basis") or it.get("deadline_rationale"),
            "scope_item_normalized": it.get("scope_item_normalized") or name,
            "schedule_status": it.get("schedule_status") or "ON_TRACK",
            "dependencies": it.get("dependencies") or [],
            "dependency_ids": it.get("dependency_ids") or it.get("dependencies") or [],
            "parent_work_package_id": it.get("parent_work_package_id"),
        }
        cleaned_work_items.append(clean_item)

    # Clean out of scope and pending review items
    oos_list = raw_artifact.get("out_of_scope_records") or raw_artifact.get("out_of_scope_items") or raw_artifact.get("out_of_scope") or []
    clean_oos = []
    for item in oos_list:
        clean_oos.append({
            "id": item.get("id"),
            "candidate_id": item.get("candidate_id"),
            "name": item.get("name"),
            "description": item.get("description") or item.get("name"),
            "scope_type": "OUT_OF_SCOPE",
            "record_type": item.get("record_type") or "Exclusion",
            "record_category": "OUT_OF_SCOPE",
            "reason_for_exclusion": item.get("reason_for_exclusion") or item.get("classification_reason"),
            "source_locator": item.get("source_locator"),
            "source_quotation": item.get("source_quotation") or item.get("evidence_text"),
            "confidence": float(item.get("confidence") or 0.9),
        })

    pr_list = raw_artifact.get("pending_review_records") or raw_artifact.get("pending_review_items") or raw_artifact.get("pending_review") or []
    clean_pr = []
    for item in pr_list:
        clean_pr.append({
            "id": item.get("id"),
            "candidate_id": item.get("candidate_id"),
            "name": item.get("name"),
            "description": item.get("description") or item.get("name"),
            "scope_type": "UNCERTAIN",
            "review_status": "PENDING_REVIEW",
            "review_reason": item.get("review_reason") or item.get("manual_review_reason"),
            "source_locator": item.get("source_locator"),
            "source_quotation": item.get("source_quotation") or item.get("evidence_text"),
            "confidence": float(item.get("confidence") or 0.8),
        })

    # Summary
    summary = dict(raw_artifact.get("summary") or {})
    summary["work_items"] = len(cleaned_work_items)
    summary["work_item_eligible_count"] = len(cleaned_work_items)
    summary["in_scope_records"] = len(cleaned_work_items)

    milestones = raw_artifact.get("milestones") or []
    pm = raw_artifact.get("payment_milestones") or milestones
    cust_deps = raw_artifact.get("customer_dependencies") or []
    commitments = raw_artifact.get("commitments") or []
    phases = raw_artifact.get("project_phases") or raw_artifact.get("timeline_facts", {}).get("raw_named_phases", [])
    work_packages = raw_artifact.get("work_packages") or []

    summary["customer_dependencies_count"] = len(cust_deps)
    summary["customer_dependency_count"] = len(cust_deps)
    summary["client_dependencies"] = len(cust_deps)
    summary["milestones_count"] = len(milestones)
    summary["milestone_count"] = len(milestones)
    summary["commitments_count"] = len(commitments)
    summary["commitment_count"] = len(commitments)
    summary["out_of_scope_records"] = len(clean_oos)
    summary["out_of_scope"] = len(clean_oos)
    summary["pending_review_count"] = len(clean_pr)
    summary["pending_review"] = len(clean_pr)

    req_hitl = bool(
        raw_artifact.get("requires_hitl") or
        (raw_artifact.get("hitl_conflict", {}).get("has_contradiction") and not raw_artifact.get("hitl_conflict", {}).get("resolution"))
    )

    return {
        "id": raw_artifact.get("id"),
        "project_id": project_id or raw_artifact.get("project_id", 0),
        "version": raw_artifact.get("version", 1),
        "status": raw_artifact.get("status", "DRAFT"),
        "artifact_status": raw_artifact.get("artifact_status", "READY"),
        "readiness_status": raw_artifact.get("readiness_status", "READY"),
        "approved_by": raw_artifact.get("approved_by"),
        "approved_at": raw_artifact.get("approved_at"),
        "created_at": raw_artifact.get("created_at"),
        "source_document_id": raw_artifact.get("source_document_id"),
        "summary": summary,
        "contract": clean_contract,
        "hitl_conflict": raw_artifact.get("hitl_conflict"),
        "requires_hitl": req_hitl,
        "project_phases": phases,
        "work_packages": work_packages,
        "work_items": cleaned_work_items,
        "scope_items": cleaned_work_items,
        "payment_milestones": pm,
        "milestones": milestones,
        "customer_dependencies": cust_deps,
        "commitments": commitments,
        "out_of_scope": clean_oos,
        "out_of_scope_items": clean_oos,
        "pending_review": clean_pr,
        "pending_review_items": clean_pr,
        "database_persistence": raw_artifact.get("database_persistence"),
    }
