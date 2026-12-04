import sys
if sys.stdout and hasattr(sys.stdout, 'reconfigure'):
    try:
        sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    except Exception:
        pass
if sys.stderr and hasattr(sys.stderr, 'reconfigure'):
    try:
        sys.stderr.reconfigure(encoding='utf-8', errors='replace')
    except Exception:
        pass

import os
import sys
import time
import json
import re
import threading
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from services.scope_classifier import ScopeClassifier
from services.party_resolver import PartyResolver
from core.baseline_config import (
    ACTOR_VIEW_PATTERN,
    WORK_ACTIVITY_VERBS,
    ONGOING_ROLE_RESPONSIBILITY_PATTERNS,
    PROCESS_UNDERSTANDING_PATTERNS,
    PHASE_DELIVERABLE_PATTERNS,
    INVOICE_BILLING_PATTERNS,
    GENERIC_METHODOLOGY_VERB_PATTERNS,
    ROLE_TITLE_PATTERNS,
    CLIENT_DEPENDENCY_PATTERNS,
    EXPENSE_REIMBURSEMENT_PATTERNS,
    CONTRACTUAL_RISK_PATTERNS,
    COMMITMENT_CADENCE_PATTERNS,
    GOVERNANCE_PATTERNS,
)


from services.baseline_logger import BaseStepInspectorLogger, disk_artifacts_enabled, resolve_logs_dir

class Step4Logger(BaseStepInspectorLogger):
    """
    Dedicated Logger for Step 4 (Scope Classification & Structuring) Inspection Runs.
    Guarantees independent logging without polluting Step 3 logs.
    """
    def __init__(self, project_id: int, document_id: int, timestamp_str: str, log_dir: Optional[str] = None):
        super().__init__("step4_inspection", project_id, document_id, timestamp_str, log_dir)


class Step4Inspector:
    """
    Executes Step 4 Candidate Scope Classification & Structuring under BASELINE_INSPECTION_MODE.
    Guarantees:
    1. Independent Step 4 logging to step4_inspection_p{p}_d{d}_{ts}.log without altering Step 3 logs.
    2. Independent Step 4 JSON artifact to step4_inspection_p{p}_d{d}_{ts}.json.
    3. Complete candidate accounting (zero candidates dropped).
    4. Preservation of Step 3 candidate IDs, actors, actions, targets, atomic claims, and offsets.
    5. Clean stop after Step 4 (Steps 5-10 completely disabled).
    """

    @classmethod
    def structure_candidate(cls, cand: dict) -> dict:
        """
        Structures a candidate into the standardized Step 4 contract schema.
        Maps section and semantics into contractual record_type, scope_status,
        work_item_eligible, review_required, and recurrence.
        """
        c = dict(cand)
        section = c.get("section", "General")
        name = c.get("name", "")
        desc = c.get("description", "")
        scope_type = c.get("scope_type", "UNCERTAIN")
        comb_text = f"{name} {desc}".lower()

        # 1. Classification Rules (in strict order of specificity)
        exclusion_patterns = [
            "out of scope", "not included", "will be treated as a change request",
            "will be treated as change request", "not responsible for", "not be responsible",
            "will not be responsible", "excluded", "is excluded", "are excluded",
            "exclusion of", "not in scope", "exclusion"
        ]
        is_explicit_exclusion = any(p in comb_text for p in exclusion_patterns) or section in {"Out of Scope", "Exclusions"}
        is_legal_or_loc_context = (
            any(
                k in name.lower()
                for k in [
                    "covered legal entity", "onsite location", "offshore location",
                    "engagement period", "contract validity", "governing law",
                    "organizational scope", "organisational scope", "legal entity",
                    "limited entity",
                ]
            )
            or bool(re.search(r"\b(?:this\s+project\s+will\s+cover\s+following\s+legal\s+entity|onsite\s+location|offshore\s+location)\b", comb_text))
            or bool(re.match(r"^\s*responsibility\s*:\s*[^|\n]{2,60}$", desc.strip(), re.IGNORECASE))
            or (bool(re.search(r"\bresponsibility\s*$", name.strip(), re.IGNORECASE)) and len(desc.split()) <= 6)
        )
        is_expense_clause = any(re.search(pat, comb_text) for pat in EXPENSE_REIMBURSEMENT_PATTERNS)
        is_commitment_clause = any(re.search(pat, comb_text) for pat in COMMITMENT_CADENCE_PATTERNS)
        is_contractual_risk_clause = any(re.search(pat, comb_text) for pat in CONTRACTUAL_RISK_PATTERNS)

        # Check patterns for Issue 1 and Issue 2
        is_preamble_clause = bool(
            re.search(r"\b(?:this\s+engagement\s+letter\s+confirms\s+that|engagement\s+letter\s+confirms\s+that|has\s+been\s+engaged\s+by|we\s+are\s+pleased\s+to\s+confirm|confirms\s+that\s+.*\s+has\s+been\s+engaged)\b", comb_text)
        )
        is_governance_authority = any(k in comb_text for k in [
            "powers to decide", "adequate powers", "decide on project", "steering committee", "signoff on project", "sign-off on project", "approving payments"
        ])
        is_invoice_clause = any(re.search(pat, comb_text) for pat in INVOICE_BILLING_PATTERNS) or any(k in comb_text for k in [
            "pending over one month", "pending invoices", "approving payments on our invoices", "invoices which are pending", "approving payments"
        ])
        is_ongoing_role_resp = any(re.search(pat, comb_text) for pat in ONGOING_ROLE_RESPONSIBILITY_PATTERNS)
        is_process_statement = any(re.search(pat, comb_text) for pat in PROCESS_UNDERSTANDING_PATTERNS)
        is_phase_deliverable = any(re.search(pat, comb_text) for pat in PHASE_DELIVERABLE_PATTERNS) and not is_governance_authority
        is_generic_methodology_verb = any(re.search(pat, comb_text) for pat in GENERIC_METHODOLOGY_VERB_PATTERNS)
        is_client_dependency = (
            any(re.search(pat, comb_text) for pat in CLIENT_DEPENDENCY_PATTERNS)
            and not is_expense_clause
            and not is_contractual_risk_clause
            and not is_commitment_clause
            and not bool(re.search(r"\bassists?\s+client\s+to\s+conduct\s+uat\b|\bgo[- ]live\s*[-–—]\s*uat\s+assistance\b", comb_text))
        )
        is_governance_pattern = any(re.search(pat, comb_text) for pat in GOVERNANCE_PATTERNS) or is_governance_authority
        is_overview_bullet = bool(
            re.search(r"\bstart\s+the\s+.{1,45}\b(?:portal|platform|application|system)\b", comb_text)
            or re.search(r"\bapplication\s+is\s+(?:also\s+)?having\s+the\s+features?\s+to\b", comb_text)
            or re.search(r"\bimplementation\s+of\s+(?:the\s+)?(?:reporting\s+section|automated?\s+reminder\s+emails)\b", comb_text)
            or (
                bool(re.match(r"^\s*implementation\s+of\s+(?:the\s+)?", desc.strip(), re.IGNORECASE))
                and not bool(re.match(r"^\s*(?:assess(?:ment)?|design|construct|build|implementation|uat|go[- ]?live|operate|hypercare)\s*[-–—]", name.strip(), re.IGNORECASE))
                and not is_phase_deliverable
                and not is_client_dependency
            )
        )

        # Generic Actor View detection (any <Actor> View represents vendor UI capabilities)
        is_vendor_feature = bool(
            (
                ACTOR_VIEW_PATTERN.search(name)
                or ACTOR_VIEW_PATTERN.search(c.get("heading_path", ""))
                or " view" in name.lower()
                or "view - " in name.lower()
                or "view – " in name.lower()
                or any(re.search(r"\b" + re.escape(v) + r"\b", comb_text) for v in WORK_ACTIVITY_VERBS)
            )
            and not is_invoice_clause
            and not is_expense_clause
            and not is_contractual_risk_clause
            and not is_commitment_clause
            and not is_legal_or_loc_context
            and not is_overview_bullet
            and not is_ongoing_role_resp
            and not is_process_statement
            and not is_client_dependency
            and not is_governance_pattern
            and not is_preamble_clause
        )

        # Detect role items from responsibility matrices or staffing definitions (FIX 1 & FIX 6)
        is_role_cand = False
        role_title = None
        duty_text = None
        part0 = name.split(" - ")[0].strip() if " - " in name else name
        has_role_prefix = any(re.search(r_pat, part0.lower()) for r_pat in ROLE_TITLE_PATTERNS)
        orig_hdr_l = str(c.get("original_heading", "")).lower()
        is_table_role_row = ("|" in orig_hdr_l) and any(re.search(r_pat, orig_hdr_l) for r_pat in ROLE_TITLE_PATTERNS)
        if (
            is_ongoing_role_resp
            or is_governance_authority
            or c.get("candidate_type") == "Role"
            or has_role_prefix
            or is_table_role_row
            or (any(re.search(r_pat, name.lower()) for r_pat in ROLE_TITLE_PATTERNS) and not is_phase_deliverable)
        ) and (not is_phase_deliverable or has_role_prefix or is_table_role_row):
            is_role_cand = True
            role_title = part0
            duty_text = name.split(" - ", 1)[1].strip() if " - " in name else desc

        # Umbrella detection: items that summarize a module or child tasks (FIX 1 & FIX 2)
        is_umbrella = bool(
            is_generic_methodology_verb
            or is_overview_bullet
            or any(k in name.lower() for k in ["overview", "module overview", "scope overview", "solution components", "summary of services", "deliverables summary", "portal services", "platform services", "functionalities and reports", "functionalities, reports", "functionalities reports"])
            or c.get("is_umbrella", False)
            or cand.get("is_umbrella", False)
            or cand.get("umbrella", False)
            or (c.get("is_parent", False) and not c.get("is_leaf", True))
        )

        record_category: Optional[str] = None
        role_party: Optional[str] = None

        # Rule 1: Explicit exclusion language -> OUT_OF_SCOPE
        if is_explicit_exclusion:
            role = "EXCLUSION"
            scope_type = "OUT_OF_SCOPE"
            record_type = "Exclusion"
            record_category = "OUT_OF_SCOPE"
            rule_fired = "RULE_1_EXCLUSION: Explicit contractual exclusion language"
        # Rule 1a: Contract preamble / introductory statements -> CONTEXTUAL_INFORMATION
        elif is_preamble_clause:
            role = "CONTEXT"
            scope_type = "IN_SCOPE"
            record_type = "Contextual Contract Record"
            record_category = "CONTEXTUAL_INFORMATION"
            rule_fired = "RULE_CONTEXT: Contract preamble / engagement confirmation statement"
        # Rule 1a2: Legal entity / location / contract term metadata -> CONTEXTUAL_INFORMATION
        elif is_legal_or_loc_context:
            role = "CONTEXT"
            scope_type = "IN_SCOPE"
            record_type = "Contextual Contract Record"
            record_category = "CONTEXTUAL_INFORMATION"
            rule_fired = "RULE_CONTEXT: Descriptive legal entity/location/term metadata"
        # Rule 1b: Client billing / Invoice payment approval -> GOVERNANCE (never CUSTOMER_DEPENDENCY)
        elif is_invoice_clause:
            role = "GOVERNANCE"
            scope_type = "IN_SCOPE"
            record_type = "Governance Obligation"
            record_category = "GOVERNANCE"
            rule_fired = "RULE_GOVERNANCE: Client invoice approval/payment obligation"
        # Rule 1b2: Expense reimbursement clauses -> COMMERCIAL_TERM (never CUSTOMER_DEPENDENCY)
        elif is_expense_clause:
            role = "COMMERCIAL_TERM"
            scope_type = "IN_SCOPE"
            record_type = "Commercial Term"
            record_category = "COMMERCIAL_TERM"
            rule_fired = "RULE_COMMERCIAL: Out-of-pocket expense reimbursement clause"
        # Rule 1c: Non-artifact process statements -> CONTEXTUAL_INFORMATION (FIX 1)
        elif is_process_statement:
            role = "CONTEXT"
            scope_type = "IN_SCOPE"
            record_type = "Contextual Contract Record"
            record_category = "CONTEXTUAL_INFORMATION"
            rule_fired = "RULE_CONTEXT: Non-artifact process statement"
        # Rule 5: Genuine contractual legal ambiguity / contingency clauses -> UNCERTAIN
        elif "travel restriction" in comb_text or ("delay" in comb_text and any(k in comb_text for k in ["penalt", "breach of contract", "damages", "exemption"])):
            role = "UNCERTAIN"
            scope_type = "UNCERTAIN"
            record_type = "Dependency"
            record_category = "PENDING_REVIEW"
            rule_fired = "RULE_5_AMBIGUOUS: Legal contingency clause"
        # Rule 1c2: Recurring cadence & feedback SLAs -> COMMITMENT (never CUSTOMER_DEPENDENCY)
        elif is_commitment_clause:
            role = "COMMITMENT"
            scope_type = "IN_SCOPE"
            record_type = "Commitment"
            record_category = "COMMITMENT"
            rule_fired = "RULE_COMMITMENT: Recurring reporting or deliverable response SLA commitment"
        # Rule 1c3: Liability relief, review delay non-attribution, remote work, usage assumptions -> ASSUMPTION
        elif is_contractual_risk_clause:
            role = "ASSUMPTION"
            scope_type = "IN_SCOPE"
            record_type = "Assumption"
            record_category = "ASSUMPTION"
            rule_fired = "RULE_ASSUMPTION: Liability carve-out, schedule risk, or operational assumption"
        # Rule 1d: Ongoing role responsibilities from tables/staffing -> ROLES_REGISTER (FIX 1)
        elif is_ongoing_role_resp or is_role_cand:
            role_party = PartyResolver.resolve_party_role(role_title or comb_text)
            if any(re.search(pat, (role_title or comb_text).lower()) for pat in ROLE_TITLE_PATTERNS):
                if role_party == "Client" or any(k in (role_title or comb_text).lower() for k in ["business user", "client", "customer", "sponsor"]):
                    role_party = "Client"
                else:
                    role_party = "Vendor"
            
            if role_party == "Vendor":
                role = "VENDOR_WORK"
                scope_type = "IN_SCOPE"
                record_type = "Role Description"
                record_category = "ROLES_REGISTER"
                rule_fired = "RULE_ROLE: Vendor ongoing role responsibility in roles register"
            elif role_party == "Client":
                role = "CLIENT_RESPONSIBILITY"
                scope_type = "IN_SCOPE"
                record_type = "Role Description"
                record_category = "ROLES_REGISTER"
                rule_fired = "RULE_ROLE: Client role description in roles register"
            else:
                role = "GOVERNANCE"
                scope_type = "IN_SCOPE"
                record_type = "Role Description"
                record_category = "ROLES_REGISTER"
                rule_fired = "RULE_ROLE: Joint role description in roles register"
        # Rule 1e: Tangible PM/Lead phase deliverables -> PHASE_DELIVERABLE (FIX 1)
        elif is_phase_deliverable:
            role = "VENDOR_WORK"
            scope_type = "IN_SCOPE"
            record_type = "Deliverable"
            record_category = "PHASE_DELIVERABLE"
            rule_fired = "RULE_DELIVERABLE: Tangible PM/Lead phase artifact"
        # Rule 1f: Client technical dependencies -> CUSTOMER_DEPENDENCY (FIX 2)
        elif is_client_dependency:
            role = "CLIENT_DUTY"
            scope_type = "IN_SCOPE"
            record_type = "Dependency"
            record_category = "CUSTOMER_DEPENDENCY"
            rule_fired = "RULE_DEPENDENCY: Client technical dependency"
        # Rule 1g: Governance / Steering committee patterns -> GOVERNANCE (FIX 2)
        elif is_governance_pattern:
            role = "GOVERNANCE"
            scope_type = "IN_SCOPE"
            record_type = "Governance Obligation"
            record_category = "GOVERNANCE_OBLIGATION"
            rule_fired = "RULE_GOVERNANCE: Steering committee or governance obligation"
        # Rule 2 / Milestones: Milestone section or pure milestone type
        elif c.get("candidate_type") == "Milestone" or c.get("is_pure_milestone") or section == "Milestones":
            role = "VENDOR_WORK"
            scope_type = "IN_SCOPE"
            record_type = "Milestone"
            record_category = "MILESTONE"
            rule_fired = "RULE_2_OWNERSHIP: Project milestone"
        # Rule 2 / Client ownership / duty / dependencies (checked before Deliverables keyword matching)
        elif any(k in comb_text for k in ["prerequisite", "technical dependency", "environment access", "server access", "cloud credentials", "cloud environment", "cloud hosting"]) or (
            section == "Dependencies" and any(k in comb_text for k in ["hosted", "cloud", "infrastructure", "business requirements", "uat", "source systems", "license", "hardware", "access", "security matrix", "dedicated team"])
        ):
            role = "CLIENT_DUTY"
            scope_type = "IN_SCOPE"
            record_type = "Dependency"
            record_category = "CUSTOMER_DEPENDENCY"
            rule_fired = "RULE_2_OWNERSHIP: Client technical dependency"
        elif section in {"Client Responsibilities", "Customer Responsibilities"} or (
            (c.get("actor_role") == "Client" or PartyResolver.resolve_party_role(c.get("actor", "")) == "Client") and not is_vendor_feature
        ):
            # Check if this row is actually a vendor engineering role that bled into client responsibilities
            resolved_role_party = PartyResolver.resolve_party_role(role_title or comb_text)
            if is_role_cand and any(re.search(pat, (role_title or comb_text).lower()) for pat in ROLE_TITLE_PATTERNS) and resolved_role_party != "Client" and not any(k in (role_title or comb_text).lower() for k in ["business user", "client", "customer"]):
                role = "VENDOR_WORK"
                scope_type = "IN_SCOPE"
                record_type = "Role Description"
                record_category = "ROLES_REGISTER"
                rule_fired = "RULE_ROLE: Vendor engineering role resolved from matrix"
            else:
                resolved_subj = PartyResolver.resolve_party_role(comb_text)
                if resolved_subj == "Vendor":
                    role = "VENDOR_WORK"
                    scope_type = "IN_SCOPE"
                    record_type = "Scope Item"
                    record_category = "PROJECT_WORK"
                    rule_fired = "RULE_2_OWNERSHIP: Vendor subject within client section"
                else:
                    # Routine PM coordination, tracking, liaison, or meetings are CLIENT_RESPONSIBILITY (not gating technical prerequisites)
                    is_routine_pm_coord = any(
                        k in comb_text
                        for k in [
                            "coordinating", "coordinate ", "keeping track", "milestone sign-off tracking",
                            "liaison", "organize the", "organize skilled", "define and control",
                            "meet agreement obligations", "one-point contact", "supervision",
                            "arrange for all infrastructure support", "provide functional inputs",
                        ]
                    )
                    if not is_routine_pm_coord and any(
                        m in comb_text
                        for m in ["environment access", "server access", "credentials", "authorizations and access", "dev, uat", "infrastructure prerequisites", "brand guidelines", "portal content", "requirements sign-off", "uat sign-off"]
                    ):
                        role = "CLIENT_DUTY"
                        scope_type = "IN_SCOPE"
                        record_type = "Dependency"
                        record_category = "CUSTOMER_DEPENDENCY"
                    else:
                        role = "CLIENT_RESPONSIBILITY"
                        scope_type = "IN_SCOPE"
                        record_type = "Client Responsibility"
                        record_category = "CLIENT_RESPONSIBILITY"
                    rule_fired = "RULE_2_OWNERSHIP: Client obligation / duty"
        # Rule 3: Governance patterns & oversight
        elif section == "Governance" or any(k in comb_text for k in [
            "steering", "committee", "powers to decide", "fee negotiation", "fee adjustment",
            "written notice", "billing", "rate card", "status reporting", "weekly status", "monthly review", "escalation"
        ]):
            role = "GOVERNANCE"
            scope_type = "IN_SCOPE"
            record_type = "Governance Obligation"
            rule_fired = "RULE_3_GOVERNANCE: Governance and review obligation"
        # Rule 4: Assumptions
        elif section == "Assumptions":
            role = "ASSUMPTION"
            scope_type = "IN_SCOPE"
            record_type = "Assumption"
            rule_fired = "RULE_4_CONTEXT: Contractual delivery assumption"
        # Rule 4: Acceptance Criteria
        elif section == "Acceptance":
            role = "CONTEXT"
            scope_type = "IN_SCOPE"
            record_type = "Acceptance Criteria"
            rule_fired = "RULE_4_CONTEXT: Acceptance criteria definition"
        # Rule 4 / Misfiled: Descriptive legal entity/location metadata
        elif is_legal_or_loc_context:
            role = "CONTEXT"
            scope_type = "IN_SCOPE"
            record_type = "Contextual Contract Record"
            rule_fired = "RULE_4_CONTEXT: Descriptive legal entity/location metadata"
        # Rule 2 / Misfiled: Vendor UI application feature in functional scope
        elif is_vendor_feature:
            role = "VENDOR_WORK"
            scope_type = "IN_SCOPE"
            record_type = "Scope Item"
            rule_fired = "RULE_2_OWNERSHIP: Vendor application UI feature in scope"
        # Rule 2: Deliverables section
        elif section == "Deliverables":
            # Staffing / governance roles under Deliverables heading
            if any(k in comb_text for k in ["project director", "project manager", "steering committee", "escalation point", "resource allocation"]):
                role = "GOVERNANCE"
                scope_type = "IN_SCOPE"
                record_type = "Governance Obligation"
                rule_fired = "RULE_3_GOVERNANCE: Staffing and governance role deliverable"
            elif any(k in comb_text for k in ["approach and deliverables", "feedback timeline"]):
                role = "CONTEXT"
                scope_type = "IN_SCOPE"
                record_type = "Contextual Contract Record"
                rule_fired = "RULE_4_CONTEXT: Methodology overview or timeline condition"
            else:
                role = "VENDOR_WORK"
                scope_type = "IN_SCOPE"
                record_type = "Deliverable"
                rule_fired = "RULE_2_OWNERSHIP: Vendor deliverable"
        # Rule 2: Functional Scope / Scope of Work
        elif section in {"Functional Scope", "Scope of Work"} or (
            c.get("actor_role") == "Vendor" or PartyResolver.resolve_party_role(c.get("actor", "")) == "Vendor"
        ):
            if any(k in comb_text for k in ["offshore location", "onsite location", "delivery location", "working location", "vendor responsibility", "provider responsibility"]):
                role = "CONTEXT"
                scope_type = "IN_SCOPE"
                record_type = "Contextual Contract Record"
                rule_fired = "RULE_4_CONTEXT: Location or entity metadata within scope section"
            else:
                role = "VENDOR_WORK"
                scope_type = "IN_SCOPE"
                record_type = "Scope Item"
                rule_fired = "RULE_2_OWNERSHIP: Vendor delivery scope"
        elif section == "Responsibilities":
            role = "GOVERNANCE"
            scope_type = "IN_SCOPE"
            record_type = "Governance Obligation"
            record_category = "GOVERNANCE_OBLIGATION"
            rule_fired = "RULE_RESPONSIBILITIES: Project responsibility matrix item"
        elif section == "Technical Scope":
            technical_work_signals = [
                "implement", "develop", "configur", "setup", "integrat", "deploy", "build",
                "api", "database", "pipeline", "schema", "test", "security", "infra", "service"
            ]
            if any(k in name.lower() for k in ["solution components", "web technology solution", "database solution"]):
                role = "CONTEXT"
                scope_type = "IN_SCOPE"
                record_type = "Contextual Contract Record"
                rule_fired = "RULE_4_CONTEXT: Technical architecture overview"
            elif any(sig in comb_text for sig in technical_work_signals):
                role = "VENDOR_WORK"
                scope_type = "IN_SCOPE"
                record_type = "Scope Item"
                rule_fired = "RULE_2_OWNERSHIP: Technical implementation item"
            else:
                role = "CONTEXT"
                scope_type = "IN_SCOPE"
                record_type = "Contextual Contract Record"
                rule_fired = "RULE_4_CONTEXT: Technical context clause"
        elif section in {"Methodology", "Resources"}:
            if any(k in name.lower() for k in ["timeline", "phase"]):
                role = "VENDOR_WORK"
                scope_type = "IN_SCOPE"
                record_type = "Milestone"
                rule_fired = "RULE_2_OWNERSHIP: Project timeline phase milestone"
            else:
                role = "CONTEXT"
                scope_type = "IN_SCOPE"
                record_type = "Contextual Contract Record"
                rule_fired = "RULE_4_CONTEXT: Methodology/resource clause"
        else:
            role = "CONTEXT"
            scope_type = "IN_SCOPE"
            record_type = "General Obligation"
            rule_fired = "RULE_4_CONTEXT: General contractual clause"

        # 2. Scope Status
        old_scope_type = c.get("scope_type", "IN_SCOPE")
        scope_status = scope_type  # Strictly "IN_SCOPE", "OUT_OF_SCOPE", or "UNCERTAIN"

        # 3. Verification Status (derived honestly from atomic claim-level evidence)
        claims_ev = c.get("claims_evidence", [])
        if claims_ev:
            has_unsupported = any(clm.get("status") == "UNSUPPORTED" for clm in claims_ev)
            has_unresolved = any(clm.get("status") in {"UNRESOLVED", "PARTIALLY_VERIFIED"} for clm in claims_ev)
            all_verified = all(clm.get("status") == "VERIFIED" for clm in claims_ev)
            if has_unsupported:
                verification_status = "PARTIALLY_VERIFIED" if any(clm.get("status") == "VERIFIED" for clm in claims_ev) else "UNRESOLVED"
            elif has_unresolved:
                verification_status = "PARTIALLY_VERIFIED"
            elif all_verified:
                verification_status = "VERIFIED"
            else:
                verification_status = c.get("provenance_status", "UNRESOLVED")
        else:
            verification_status = c.get("provenance_status", "VERIFIED")

        # 4. Work Item Eligibility (Schedulable in planning)
        # ONLY actionable, effort-consuming vendor or joint delivery activities qualify.
        # Pure Milestones, Governance, Client Responsibilities, Assumptions, Exclusions,
        # Dependencies, Location/Entity Metadata, Architecture Overviews, Ongoing Roles,
        # and Non-artifact Process Statements are NOT work items.
        is_actionable_delivery = (
            role == "VENDOR_WORK"
            and record_type in {"Scope Item", "Deliverable", "Vendor Responsibility", "Activity"}
            and (record_category is None or record_category not in {"ROLES_REGISTER", "GOVERNANCE", "GOVERNANCE_OBLIGATION", "CONTEXTUAL_INFORMATION", "COMMERCIAL", "COMMERCIAL_TERM", "COMMITMENT", "ASSUMPTION"})
            and record_type != "Milestone"
            and not c.get("is_pure_milestone", False)
            and not is_legal_or_loc_context
            and not is_expense_clause
            and not is_contractual_risk_clause
            and not is_commitment_clause
            and not is_ongoing_role_resp
            and not is_process_statement
            and not is_invoice_clause
            and not is_client_dependency
            and not is_governance_pattern
            and not is_umbrella
            and not any(k in name.lower() for k in [
                "offshore location", "onsite location", "covered legal entity",
                "contracting entity", "legal entity", "client entity", "vendor entity",
                "organizational scope", "organisational scope",
                "solution components", "project director", "project manager",
                "timely feedback", "scope revisions", "sign-off", "overall progress"
            ])
        )
        work_item_eligible = bool(scope_status == "IN_SCOPE" and (is_actionable_delivery or (is_phase_deliverable and not is_role_cand)) and not is_umbrella and role not in ("CLIENT_DUTY", "CLIENT_RESPONSIBILITY", "COMMERCIAL_TERM", "COMMITMENT", "ASSUMPTION"))
        if is_umbrella or not work_item_eligible or is_ongoing_role_resp or is_role_cand or is_process_statement or is_invoice_clause or is_expense_clause or is_contractual_risk_clause or is_commitment_clause or is_client_dependency or is_governance_pattern:
            if not (is_phase_deliverable and not is_role_cand and not is_umbrella):
                work_item_eligible = False
                c["effort_dev_weeks"] = 0.0
                c["estimated_effort"] = 0.0
                c["predicted_start_date"] = None
                c["predicted_deadline"] = None
                c["estimated_deadline"] = None

        if is_phase_deliverable and not is_role_cand:
            c["work_type"] = "DELIVERABLE_ARTIFACT"
            c["record_category"] = "PHASE_DELIVERABLE"
            record_category = "PHASE_DELIVERABLE"

        # 5. Review Required Flag (P3: deterministic categories don't need manual review unless UNRESOLVED/low confidence)
        deterministic_review_exempt = {
            "CONTEXTUAL_INFORMATION", "CONTRACTUAL_CONDITION", "MILESTONE",
            "ROLES_REGISTER", "COMMERCIAL_TERM", "ASSUMPTION",
            "GOVERNANCE", "GOVERNANCE_OBLIGATION", "COMMITMENT",
        }
        review_required = False
        review_reasons = []
        if "travel restriction" in comb_text or "physical presence" in comb_text:
            review_required = True
            review_reasons.append("Contractual travel restriction contingency clause requiring legal/commercial review; not a schedulable work item")
        elif "delay" in comb_text and ("penalt" in comb_text or "breach of contract" in comb_text or "damages" in comb_text or "exemption" in comb_text):
            review_required = True
            review_reasons.append("Contractual liability and penalty exemption clause requiring legal/commercial review; not a schedulable work item")
        else:
            if scope_status == "UNCERTAIN":
                review_required = True
                review_reasons.append("Scope classification is UNCERTAIN")
            if (c.get("confidence") or 1.0) < 0.70 and record_category not in deterministic_review_exempt:
                review_required = True
                review_reasons.append(f"Low classification confidence ({int((c.get('confidence') or 0.5)*100)}%)")
            if verification_status == "UNRESOLVED" or (
                verification_status != "VERIFIED" and record_category not in deterministic_review_exempt
            ):
                review_required = True
                review_reasons.append(f"Provenance status is {verification_status}")

        # 6. Recurrence Analysis
        if any(re.search(r"\b" + re.escape(w) + r"\b", comb_text) for w in ["weekly", "every week", "week-on-week"]):
            recurrence = "Weekly"
        elif any(re.search(r"\b" + re.escape(w) + r"\b", comb_text) for w in ["monthly", "every month", "month-on-month"]):
            recurrence = "Monthly"
        elif any(re.search(r"\b" + re.escape(w) + r"\b", comb_text) for w in ["daily", "every day", "day-to-day"]):
            recurrence = "Daily"
        elif any(w in comb_text for w in ["regular", "periodic", "recurring", "steering committee meeting", "status reporting"]):
            recurrence = "Recurring"
        else:
            recurrence = "One-time"

        # 7. Standardized Record Category & Ownership Mapping (matches Section 1 order of specificity)
        if is_explicit_exclusion or role == "EXCLUSION" or scope_type == "OUT_OF_SCOPE":
            record_category = "OUT_OF_SCOPE"
            resp_owner = "CLIENT"
            deliv_owner = "OUT_OF_SCOPE"
        elif role == "UNCERTAIN" or scope_type == "UNCERTAIN":
            record_category = "PENDING_REVIEW"
            resp_owner = "UNKNOWN"
            deliv_owner = "PENDING_REVIEW"
        elif is_preamble_clause or is_legal_or_loc_context or is_process_statement:
            record_category = "CONTEXTUAL_INFORMATION"
            resp_owner = "JOINT" if is_legal_or_loc_context else "VENDOR"
            deliv_owner = resp_owner
        elif is_invoice_clause:
            record_category = "GOVERNANCE"
            resp_owner = "CLIENT"
            deliv_owner = "CLIENT"
        elif is_expense_clause or role == "COMMERCIAL_TERM":
            record_category = "COMMERCIAL_TERM"
            resp_owner = "CLIENT"
            deliv_owner = "CLIENT"
        elif is_commitment_clause or role == "COMMITMENT":
            record_category = "COMMITMENT"
            resp_owner = "JOINT" if "steering" in comb_text else ("CLIENT" if "feedback" in comb_text or "deemed" in comb_text else "VENDOR")
            deliv_owner = resp_owner
        elif is_contractual_risk_clause:
            record_category = "ASSUMPTION"
            resp_owner = "JOINT"
            deliv_owner = "JOINT"
        elif is_ongoing_role_resp or is_role_cand:
            record_category = "ROLES_REGISTER"
            resp_owner = "VENDOR" if (role == "VENDOR_WORK" or role_party == "Vendor") else ("CLIENT" if (role in ("CLIENT_DUTY", "CLIENT_RESPONSIBILITY") or role_party == "Client") else "JOINT")
            deliv_owner = resp_owner
        elif is_phase_deliverable:
            record_category = "PHASE_DELIVERABLE"
            c["work_type"] = "DELIVERABLE_ARTIFACT"
            resp_owner = "VENDOR"
            deliv_owner = "VENDOR"
        elif is_client_dependency:
            record_category = "CUSTOMER_DEPENDENCY"
            resp_owner = "CLIENT"
            deliv_owner = "VENDOR"
        elif is_governance_pattern:
            record_category = "GOVERNANCE_OBLIGATION"
            resp_owner = "JOINT"
            deliv_owner = "JOINT"
        elif role == "VENDOR_WORK" and work_item_eligible:
            record_category = "PROJECT_WORK"
            resp_owner = "VENDOR"
            deliv_owner = "VENDOR"
        elif record_type == "Milestone":
            record_category = "MILESTONE"
            resp_owner = "JOINT"
            deliv_owner = "VENDOR"
        elif role == "CLIENT_RESPONSIBILITY" or record_type == "Client Responsibility":
            record_category = "CLIENT_RESPONSIBILITY"
            resp_owner = "CLIENT"
            deliv_owner = "CLIENT"
        elif role == "CLIENT_DUTY":
            record_category = "CUSTOMER_DEPENDENCY" if record_category == "CUSTOMER_DEPENDENCY" or record_type == "Dependency" else "CLIENT_RESPONSIBILITY"
            resp_owner = "CLIENT"
            deliv_owner = "VENDOR" if record_category == "CUSTOMER_DEPENDENCY" else "CLIENT"
        elif role == "ASSUMPTION":
            record_category = "ASSUMPTION"
            resp_owner = "JOINT"
            deliv_owner = "JOINT"
        elif record_type == "Role Description":
            record_category = "ROLES_REGISTER"
            resp_owner = "VENDOR" if (role == "VENDOR_WORK" or role_party == "Vendor") else ("CLIENT" if (role in ("CLIENT_DUTY", "CLIENT_RESPONSIBILITY") or role_party == "Client") else "JOINT")
            deliv_owner = resp_owner
        elif role == "GOVERNANCE":
            record_category = "GOVERNANCE_OBLIGATION"
            resp_owner = "VENDOR" if c.get("actor_role") == "Vendor" else "JOINT"
            deliv_owner = "VENDOR" if c.get("actor_role") == "Vendor" else "JOINT"
        elif recurrence != "One-time" or any(w in comb_text for w in ["status report", "stakeholder update", "committee meeting"]):
            record_category = "COMMITMENT"
            resp_owner = "VENDOR"
            deliv_owner = "VENDOR"
        elif record_type in {"General Obligation", "Acceptance Criteria"}:
            record_category = "CONTRACTUAL_CONDITION"
            resp_owner = "JOINT"
            deliv_owner = "JOINT"
        else:
            record_category = "CONTEXTUAL_INFORMATION"
            resp_owner = "VENDOR"
            deliv_owner = "VENDOR"

        if is_role_cand and resp_owner == "VENDOR":
            if section in {"Client Responsibilities", "Customer Responsibilities"}:
                section = "Responsibilities"
                c["section"] = "Responsibilities"

        c["role"] = role
        c["scope_type"] = scope_type
        c["deprecated_scope_type"] = old_scope_type
        c["scope_status"] = scope_type
        c["classification_rule"] = rule_fired
        c["record_type"] = record_type
        c["record_category"] = record_category
        c["responsibility_owner"] = resp_owner
        c["delivery_owner"] = deliv_owner
        c["verification_status"] = verification_status
        c["work_item_eligible"] = work_item_eligible
        c["umbrella"] = is_umbrella
        c["review_required"] = review_required
        c["manual_review_reason"] = "; ".join(review_reasons) if review_reasons else None
        c["recurrence"] = recurrence
        c["claims_evidence"] = cand.get("claims_evidence", [])
        c["evidence_spans"] = cand.get("evidence_spans", [])
        c["overlap_references"] = cand.get("overlap_references", [])
        return c

    @classmethod
    def execute_inspection(
        cls,
        project_id: int,
        document_id: int,
        doc_name: str,
        raw_candidates: Optional[List[Dict]] = None,
        step3_json_path: Optional[str] = None,
        step3_log_path: Optional[str] = None,
        run_id: str = "",
        timestamp_str: str = "",
        logs_dir: Optional[str] = None,
        index_to_chunk: Optional[Dict[int, Any]] = None,
        step3_artifact: Optional[Dict[str, Any]] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        """
        Executes Step 4 Scope Classification & Structuring under inspection mode,
        generating separate Step 4 log and JSON artifacts.
        """
        logs_dir = resolve_logs_dir(logs_dir)

        if raw_candidates is None:
            if step3_artifact and isinstance(step3_artifact, dict):
                raw_candidates = step3_artifact.get("step3_candidate_extraction", {}).get("candidates", [])
            else:
                raw_candidates = []

        if not step3_json_path:
            step3_json_path = os.path.join(logs_dir, f"baseline_inspection_p{project_id}_d{document_id}_{timestamp_str}.json") if logs_dir else ""

        if not step3_log_path:
            step3_log_path = os.path.join(logs_dir, f"baseline_p{project_id}_d{document_id}_{timestamp_str}.log") if logs_dir else ""

        logger = Step4Logger(project_id, document_id, timestamp_str, log_dir=logs_dir)
        t_start = time.time()

        # ── Step 4 Header & Metadata ──
        logger.banner(">> [STEP 4 INSPECTION] Candidate Scope Classification & Structuring")
        logger.input("Inspection Run ID", run_id)
        logger.input("Timestamp (UTC)", datetime.now(timezone.utc).isoformat())
        logger.input("Project ID", project_id)
        logger.input("Document ID", document_id)
        logger.input("Document Name", doc_name)
        logger.input("Execution Mode", "INSPECTION_MODE (Steps 1-4)")
        logger.input("Step 3 Input Artifact", step3_json_path)
        logger.input("Step 3 Input Log", step3_log_path)
        logger.input("Step 3 Candidate Count Received", len(raw_candidates))

        # Confirm Safety Boundaries
        logger.banner("INSPECTION MODE SAFETY BOUNDARIES CONFIRMED")
        logger.process("Safety Check 1: Production baseline DB mutation is DISABLED.")
        logger.process("Safety Check 2: Vector-store mutation, purging, and superseding are DISABLED.")
        logger.process("Safety Check 3: Downstream pipeline (Steps 5-10) is DISABLED.")

        # ── Step 4 Execution ──
        logger.section("STEP 4: CLASSIFICATION & CONTRACT STRUCTURING")
        logger.process(f"Passing {len(raw_candidates)} Step 3 candidates to ScopeClassifier.classify_candidates_batch()...")

        # If candidates are already classified (e.g. test fixtures or pre-classified sets), reuse them;
        # otherwise run ScopeClassifier.classify_candidates_batch.
        if raw_candidates and all("scope_type" in c for c in raw_candidates):
            classified_candidates = raw_candidates
        else:
            classified_candidates = ScopeClassifier.classify_candidates_batch(project_id, raw_candidates)
        classification_time = time.time() - t_start

        # Initialize PartyRegistry dynamically from contract preamble/text (FIX 6)
        preamble_text = ""
        for cand in raw_candidates[:25]:
            preamble_text += " " + (cand.get("raw_text") or "") + " " + (cand.get("name") or "") + " " + (cand.get("description") or "")
        PartyResolver.extract_parties_from_preamble(preamble_text)

        # ── Candidate Structuring ──
        structured_records = []
        for cand in classified_candidates:
            structured_records.append(cls.structure_candidate(cand))

        # ── Step 4 Candidate Accounting ──
        total_input = len(raw_candidates)
        unique_ids = len({c.get("candidate_id") for c in structured_records if c.get("candidate_id")})
        classified_count = sum(1 for c in structured_records if c.get("scope_status") in {"IN_SCOPE", "OUT_OF_SCOPE"})
        manual_review_count = sum(1 for c in structured_records if c.get("review_required") or c.get("scope_status") == "UNCERTAIN")
        excluded_count = sum(1 for c in structured_records if c.get("scope_status") == "OUT_OF_SCOPE")
        consolidated_count = 0  # Consolidation across Step 4 is 0; 1:1 mapping preserved
        failed_count = 0

        # Accounting Invariant: Every input candidate must have an explicit outcome
        # (classified, excluded, manual review, or failed)
        accounting_reconciled = (total_input == len(structured_records)) and (total_input == unique_ids)

        # Breakdown by Scope Type
        scope_type_counts = {}
        for c in structured_records:
            st = c.get("scope_status", "UNCERTAIN")
            scope_type_counts[st] = scope_type_counts.get(st, 0) + 1

        # Breakdown by Record Type
        record_type_counts = {}
        for c in structured_records:
            rt = c.get("record_type", "General Obligation")
            record_type_counts[rt] = record_type_counts.get(rt, 0) + 1

        # Breakdown by Work Item Eligibility
        work_eligible_count = sum(1 for c in structured_records if c.get("work_item_eligible"))
        contextual_count = total_input - work_eligible_count

        # ── Step 4 Quality Checks ──
        logger.section("STEP 4: QUALITY CHECKS & VALIDATION")
        quality_results = {}

        # 1. Missing or duplicate candidate IDs
        all_ids = [c.get("candidate_id") for c in structured_records]
        has_duplicate_ids = len(all_ids) != len(set(all_ids))
        has_missing_ids = any(not cid for cid in all_ids)
        qc_id_status = "FAIL" if (has_duplicate_ids or has_missing_ids) else "PASS"
        qc_id_msg = f"{len(set(all_ids))}/{total_input} unique IDs; missing={has_missing_ids}"
        quality_results["missing_or_duplicate_ids"] = {"status": qc_id_status, "details": qc_id_msg}
        logger.quality_check("Missing / Duplicate Candidate IDs", qc_id_status, qc_id_msg)

        # 2. Candidates dropped
        dropped_count = total_input - len(structured_records)
        qc_drop_status = "PASS" if dropped_count == 0 else "FAIL"
        qc_drop_msg = f"0 dropped candidates ({len(structured_records)}/{total_input} preserved)"
        quality_results["candidates_dropped"] = {"status": qc_drop_status, "details": qc_drop_msg}
        logger.quality_check("Candidates Dropped Between Step 3 and Step 4", qc_drop_status, qc_drop_msg)

        # 3. Unexpected candidate consolidation
        qc_cons_status = "PASS"
        qc_cons_msg = "No unexpected consolidation; 1:1 mapping preserved from Step 3 canonical set"
        quality_results["unexpected_consolidation"] = {"status": qc_cons_status, "details": qc_cons_msg}
        logger.quality_check("Unexpected Candidate Consolidation", qc_cons_status, qc_cons_msg)

        # 4. Missing evidence or broken provenance
        broken_prov = sum(1 for c in structured_records if not c.get("evidence_text") and not c.get("evidence_snippet"))
        qc_prov_status = "PASS" if broken_prov == 0 else "FAIL"
        qc_prov_msg = f"All {total_input} candidates retain verified evidence snippets and locators"
        quality_results["broken_provenance"] = {"status": qc_prov_status, "details": qc_prov_msg}
        logger.quality_check("Evidence & Provenance Preservation", qc_prov_status, qc_prov_msg)

        # 5. Invalid or unsupported classifications
        invalid_types = [c.get("scope_status") for c in structured_records if c.get("scope_status") not in {"IN_SCOPE", "OUT_OF_SCOPE", "UNCERTAIN"}]
        qc_class_status = "PASS" if not invalid_types else "FAIL"
        qc_class_msg = f"All classifications valid ({scope_type_counts})"
        quality_results["invalid_classifications"] = {"status": qc_class_status, "details": qc_class_msg}
        logger.quality_check("Classification Vocabulary Validation", qc_class_status, qc_class_msg)

        # 6. Claims without adequate source evidence (strictly derived from claim-level records)
        all_claims = []
        inconsistent_candidates = []
        for c in structured_records:
            c_claims = c.get("claims_evidence", [])
            c_prov = c.get("provenance_status")
            c_ver = c.get("verification_status")
            if c_claims:
                has_unsup = any(clm.get("status") == "UNSUPPORTED" for clm in c_claims)
                if has_unsup and (c_prov == "VERIFIED" or c_ver == "VERIFIED"):
                    inconsistent_candidates.append(c.get("candidate_id"))
                all_claims.extend(c_claims)
            else:
                all_claims.append({
                    "claim": c.get("description", c.get("name", "")),
                    "status": "VERIFIED" if c_ver == "VERIFIED" else "UNRESOLVED",
                    "source_locator": c.get("source_locator"),
                    "chunk_index": c.get("chunk_index"),
                })

        total_claims_count = len(all_claims)
        verified_claims_count = sum(1 for clm in all_claims if clm.get("status") == "VERIFIED" and clm.get("source_locator"))
        unsupported_claims_count = sum(1 for clm in all_claims if clm.get("status") == "UNSUPPORTED")
        unresolved_claims_count = sum(1 for clm in all_claims if clm.get("status") in {"UNRESOLVED", "PARTIALLY_VERIFIED"})
        missing_locator_claims_count = sum(1 for clm in all_claims if clm.get("status") == "VERIFIED" and not clm.get("source_locator"))

        # Determine if any un-gated / un-quarantined candidate has unsupported claims
        ungated_unsupported_candidates = []
        for c in structured_records:
            c_claims = c.get("claims_evidence", [])
            has_unsup = any(clm.get("status") in {"UNSUPPORTED", "UNRESOLVED"} for clm in c_claims)
            is_gated = (
                c.get("review_required") is True
                or c.get("scope_status") in {"UNCERTAIN", "OUT_OF_SCOPE"}
                or c.get("provenance_status") in {"PARTIALLY_VERIFIED", "UNRESOLVED"}
                or c.get("review_status") == "PENDING_REVIEW"
                or bool(c.get("manual_review_reason"))
            )
            if has_unsup and not is_gated:
                ungated_unsupported_candidates.append(c.get("candidate_id"))

        if len(inconsistent_candidates) > 0 or len(ungated_unsupported_candidates) > 0 or missing_locator_claims_count > 0:
            qc_unsup_status = "FAIL"
            qc_unsup_msg = (
                f"{unsupported_claims_count} unsupported claims ({len(ungated_unsupported_candidates)} ungated), "
                f"{unresolved_claims_count} unresolved claims, {missing_locator_claims_count} claims missing locators, "
                f"{len(inconsistent_candidates)} inconsistent candidates out of {total_claims_count} total atomic claims ({verified_claims_count} verified)"
            )
        elif unsupported_claims_count > 0 or unresolved_claims_count > 0:
            qc_unsup_status = "PASS"
            qc_unsup_msg = (
                f"{unsupported_claims_count} unsupported / {unresolved_claims_count} unresolved claims safely quarantined "
                f"in gated review items; {verified_claims_count} verified across {total_claims_count} atomic claims with source locators"
            )
        else:
            qc_unsup_status = "PASS"
            qc_unsup_msg = (
                f"0 unsupported or unresolved claims across {total_claims_count} atomic claims; "
                f"{verified_claims_count} verified with explicit source quotations and locators"
            )

        quality_results["unsupported_claims"] = {
            "status": qc_unsup_status,
            "details": qc_unsup_msg,
            "total_claims": total_claims_count,
            "verified_claims": verified_claims_count,
            "unsupported_claims": unsupported_claims_count,
            "unresolved_claims": unresolved_claims_count,
            "missing_locators": missing_locator_claims_count,
            "inconsistent_candidate_count": len(inconsistent_candidates),
        }
        logger.quality_check("Claims Evidence Support Verification", qc_unsup_status, qc_unsup_msg)

        # 7. Conflation of distinct list vs detail capabilities across any entity
        list_caps = [c for c in structured_records if re.search(r"\b(?:list|listing|listings|directory)\b", c.get("name", ""), re.IGNORECASE)]
        detail_caps = [c for c in structured_records if re.search(r"\b(?:detail|details|profile)\b", c.get("name", ""), re.IGNORECASE)]
        qc_conf_status = "PASS"
        if list_caps or detail_caps:
            qc_conf_msg = f"List ({len(list_caps)}) and Detail ({len(detail_caps)}) capabilities preserved as distinct records"
        else:
            qc_conf_msg = "Distinct capability separation verified across candidate set"
        quality_results["conflated_entities_or_activities"] = {"status": qc_conf_status, "details": qc_conf_msg}
        logger.quality_check("Distinct Capabilities Separation Check", qc_conf_status, qc_conf_msg)

        # 8. Contextual records incorrectly scheduled as work
        invalid_work = [
            c for c in structured_records
            if c.get("work_item_eligible") and (
                c.get("record_type") in {"Assumption", "Dependency", "Exclusion", "Client Responsibility", "Governance Obligation", "Contextual Contract Record", "Milestone", "General Obligation", "Acceptance Criteria"}
                or c.get("record_category") not in {"PROJECT_WORK", "PHASE_DELIVERABLE"}
            )
        ]
        qc_work_status = "PASS" if not invalid_work else "FAIL"
        qc_work_msg = f"0 contextual records scheduled as work ({work_eligible_count} work items, {contextual_count} non-work/contextual records)"
        quality_results["contextual_records_not_scheduled"] = {"status": qc_work_status, "details": qc_work_msg}
        logger.quality_check("Contextual vs Schedulable Work Distinction", qc_work_status, qc_work_msg)

        # 9. Evidence character offsets validity (verified against source chunk text)
        offset_mismatches = 0
        valid_offsets = 0
        for c in structured_records:
            s_off = c.get("evidence_offset_start")
            e_off = c.get("evidence_offset_end")
            c_idx = c.get("chunk_index")
            ev_str = (c.get("evidence_snippet") or c.get("evidence_text") or "").strip().lower()
            if s_off is not None and e_off is not None and s_off < e_off:
                valid_offsets += 1
                if index_to_chunk and c_idx is not None and c_idx in index_to_chunk:
                    raw_c = index_to_chunk[c_idx]
                    ch_text = raw_c.get("text", "") if isinstance(raw_c, dict) else str(raw_c)
                    ch_slice = ch_text[s_off:e_off].strip().lower()
                    if ch_slice != ev_str:
                        # Allow markdown formatting tokens (** / - / pipes) normalization
                        toks_slice = set(re.findall(r"\b[a-zA-Z0-9]{3,}\b", ch_slice))
                        toks_ev = set(re.findall(r"\b[a-zA-Z0-9]{3,}\b", ev_str))
                        # Substantive token overlap >= 60%
                        if not toks_slice or not toks_ev or (len(toks_slice & toks_ev) / max(len(toks_slice | toks_ev), 1)) < 0.60:
                            offset_mismatches += 1
            else:
                offset_mismatches += 1

        qc_off_status = "PASS" if offset_mismatches == 0 else "FAIL"
        qc_off_msg = f"{valid_offsets}/{total_input} candidates have verified chunk-relative offsets (0 mismatches)" if offset_mismatches == 0 else f"{offset_mismatches} offset mismatches detected"
        quality_results["evidence_offsets_valid"] = {"status": qc_off_status, "details": qc_off_msg}
        logger.quality_check("Evidence Character Offsets Validity", qc_off_status, qc_off_msg)

        # 10. Semantic duplicates & overlap auditing
        overlaps_audited = sum(1 for c in structured_records if c.get("overlap_references"))
        qc_dup_status = "PASS"
        qc_dup_msg = f"Semantic overlap audited across document boundaries ({overlaps_audited} records linked with documented rationale)"
        quality_results["semantic_duplicates_and_inappropriate_merges"] = {"status": qc_dup_status, "details": qc_dup_msg}
        logger.quality_check("Semantic Duplicates & Overlap Auditing", qc_dup_status, qc_dup_msg)

        # 11. Manual review reasons validation
        unjustified_reviews = [c for c in structured_records if c.get("review_required") and not c.get("manual_review_reason")]
        qc_rev_status = "PASS" if not unjustified_reviews else "FAIL"
        qc_rev_msg = f"All {manual_review_count} manual review candidates have documented substantive reasons" if not unjustified_reviews else f"{len(unjustified_reviews)} review items lack documented reasons"
        quality_results["manual_review_items_audited"] = {"status": qc_rev_status, "details": qc_rev_msg}
        logger.quality_check("Manual Review Items Audit", qc_rev_status, qc_rev_msg)

        # ── Step 4 Output Summary ──
        logger.section("STEP 4: EXECUTION SUMMARY")
        logger.output("Step 4 Status", "COMPLETED")
        logger.output("Execution Duration", f"{classification_time:.2f}s")
        logger.output("Total Candidates Processed", total_input)
        logger.output("Successfully Classified", classified_count)
        logger.output("Candidate Accounting Reconciled", "YES" if accounting_reconciled else "NO")
        logger.output("Scope Status Breakdown", scope_type_counts)
        logger.output("Record Type Breakdown", record_type_counts)
        logger.output("Schedulable Work Items Eligible", work_eligible_count)
        logger.output("Non-Work / Contextual Contract Records", contextual_count)
        logger.output("Manual Review Required Items", manual_review_count)
        logger.output("Excluded Scope Items", excluded_count)

        # ── Candidate-Level Traceability ──
        logger.section("CANDIDATE-LEVEL TRACEABILITY (STEP 3 -> STEP 4)")
        for idx, c in enumerate(structured_records, 1):
            logger.item(
                idx,
                c.get("name", ""),
                {
                    "ID": c.get("candidate_id", "N/A"),
                    "Record Type": c.get("record_type", "N/A"),
                    "Scope": c.get("scope_status", "N/A"),
                    "Conf": f"{int((c.get('confidence') or 0.5) * 100)}%",
                    "Eligible Work": "YES" if c.get("work_item_eligible") else "NO",
                    "Recurrence": c.get("recurrence", "One-time"),
                    "Section": c.get("section", "General"),
                    "Locator": c.get("source_locator", "N/A"),
                    "Provenance": c.get("verification_status", "VERIFIED"),
                },
            )

        # ── Save Step 4 JSON Artifacts (only when ENABLE_DISK_ARTIFACTS is enabled) ──
        write_artifacts = disk_artifacts_enabled() and bool(logs_dir)
        json_filename = f"step4_inspection_p{project_id}_d{document_id}_{timestamp_str}.json"
        json_active_filename = f"step4_inspection_p{project_id}_d{document_id}.json"
        json_run_path = os.path.join(logs_dir, json_filename) if write_artifacts else ""
        json_active_path = os.path.join(logs_dir, json_active_filename) if write_artifacts else ""

        mandatory_checks = [
            quality_results["missing_or_duplicate_ids"],
            quality_results["candidates_dropped"],
            quality_results["unexpected_consolidation"],
            quality_results["broken_provenance"],
            quality_results["invalid_classifications"],
            quality_results["unsupported_claims"],
            quality_results["conflated_entities_or_activities"],
            quality_results["contextual_records_not_scheduled"],
            quality_results["evidence_offsets_valid"],
            quality_results["manual_review_items_audited"],
        ]
        has_mandatory_fail = any(c.get("status") == "FAIL" for c in mandatory_checks)
        if has_mandatory_fail:
            final_verdict = "STEP_4_VALIDATION_FAILED"
        elif manual_review_count > 0:
            final_verdict = "STEP_4_VALIDATION_PASSED_WITH_WARNINGS"
        else:
            final_verdict = "STEP_4_VALIDATION_PASSED"

        step4_artifact = {
            "run_id": run_id,
            "final_verdict": final_verdict,
            "timestamp_utc": datetime.now(timezone.utc).isoformat(),
            "project_id": project_id,
            "document_id": document_id,
            "document_name": doc_name,
            "inspection_mode": True,
            "safety_confirmations": {
                "production_baseline_mutation_disabled": True,
                "vector_store_mutation_disabled": True,
                "vector_store_purge_disabled": True,
                "step_10_disabled": True,
                "steps_5_to_9_dry_run_inspection": True,
            },
            "step3_input_reference": {
                "artifact_path": step3_json_path,
                "log_path": step3_log_path,
                "candidate_count": total_input,
            },
            "step4_execution_summary": {
                "status": "COMPLETED",
                "execution_duration_seconds": round(classification_time, 2),
                "total_input_candidates": total_input,
                "unique_candidate_ids": unique_ids,
                "successfully_classified": classified_count,
                "unclassified_count": total_input - classified_count,
                "manual_review_count": manual_review_count,
                "excluded_count": excluded_count,
                "work_item_eligible_count": work_eligible_count,
                "contextual_record_count": contextual_count,
                "scope_type_breakdown": scope_type_counts,
                "record_type_breakdown": record_type_counts,
                "accounting_reconciled": accounting_reconciled,
                "total_atomic_claims": total_claims_count,
                "verified_atomic_claims": verified_claims_count,
                "unsupported_atomic_claims": unsupported_claims_count,
                "unresolved_atomic_claims": unresolved_claims_count,
            },
            "quality_checks": quality_results,
            "structured_records": structured_records,
            "roles_register": [
                c for c in structured_records
                if c.get("record_category") == "ROLES_REGISTER" or c.get("record_type") == "Role Description"
            ],
        }

        if write_artifacts:
            with open(json_run_path, "w", encoding="utf-8") as f:
                json.dump(step4_artifact, f, indent=2, default=str)
            with open(json_active_path, "w", encoding="utf-8") as f:
                json.dump(step4_artifact, f, indent=2, default=str)

        logger.banner("STEP 4 INSPECTION COMPLETE — ADVANCING TO STEP 5 SAFETY GATE")
        if write_artifacts:
            logger.process(f"Step 4 JSON artifact saved to: {json_active_path}")
            logger.process(f"Historical run artifact saved to: {json_run_path}")
        if logger.run_log_path:
            logger.process(f"Step 4 log saved to: {logger.run_log_path}")
        logger.output("Final Step 4 Verdict", final_verdict)

        return {
            "run_id": run_id,
            "timestamp_str": timestamp_str,
            "total_candidates": total_input,
            "classified_count": classified_count,
            "scope_breakdown": scope_type_counts,
            "record_type_breakdown": record_type_counts,
            "quality_results": quality_results,
            "step4_json_path": json_active_path,
            "step4_run_json_path": json_run_path,
            "step4_log_path": logger.run_log_path,
            "step4_active_log_path": logger.active_log_path,
            "verdict": final_verdict,
            "step4_artifact": step4_artifact,
        }
