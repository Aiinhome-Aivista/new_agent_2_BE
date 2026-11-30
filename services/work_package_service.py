"""
WorkPackageService
==================
Two-layer work structure and contract hygiene engine (Fix 2).

Responsibilities:
1. Two-Layer Structure: Groups granular PROJECT_WORK items into authoritative Work Packages
   by Module (e.g. title prefix / heading) and Feature Family (actor-view, function),
   plus Cross-Cutting Phase Packages (design, test, UAT support, training, cutover/go-live, hypercare/handover).
2. Hierarchy Guarantees: Every child PROJECT_WORK item belongs to exactly one package.
   Each package defines window [start_date, end_date], effort (sum of children),
   and automatic progress rollup.
3. Hygiene: Merges duplicate artifact references across sections, merges near-duplicates,
   sets umbrella effort to 0.0, routes vague records to pending review, and ensures
   decision-power statements map to the roles register.
"""

from __future__ import annotations

import re
import difflib
from typing import Any, Dict, List, Optional, Set, Tuple
from datetime import datetime, date

from core.baseline_config import (
    CROSS_CUTTING_PHASE_PACKAGES,
    PHASE_PLACEMENT_KEYWORDS,
    RECORD_CLASSES,
    ACTOR_VIEW_PATTERN,
    WORK_ACTIVITY_VERBS,
    ROLE_TITLE_PATTERNS,
    GENERIC_METHODOLOGY_VERB_PATTERNS,
)


class WorkPackageService:
    """
    Manages the two-layer hierarchical work structure:
    Layer 1: Work Packages (Modules, Feature Families, Cross-Cutting Phase Packages)
    Layer 2: Actionable Leaf Work Items (capacity-bearing developer tasks with labelled estimates)
    """

    @classmethod
    def apply_hygiene(
        cls,
        records: List[Dict[str, Any]],
        roles_register: Optional[List[Dict[str, Any]]] = None,
    ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]]]:
        """
        Applies contract hygiene rules:
        1. Merges records for the same artifact named across different sections, concatenating quotes.
        2. Merges near-duplicate names within a heading path.
        3. Sets umbrella records to effort=0.0 and date_provenance='NONE'.
        4. Vague records (no verb and no tangible deliverable noun) -> pending review (UNCERTAIN).
        5. Role and decision-power statements -> roles register.

        Returns: (hygienic_records, pending_review_additions, roles_register_additions)
        """
        cleaned_records: List[Dict[str, Any]] = []
        pending_review: List[Dict[str, Any]] = []
        roles_additions: List[Dict[str, Any]] = []

        seen_normalized_keys: Dict[str, Dict[str, Any]] = {}
        target_roles = roles_register or []
        existing_role_names = {r.get("name", "").lower().strip() for r in target_roles if r.get("name")}

        for rec in records:
            r = dict(rec)
            name = (r.get("name") or r.get("item_name") or "").strip()
            desc = (r.get("description") or "").strip()
            comb = f"{name} {desc}".lower()
            rec_cat = (r.get("record_category") or "").upper()
            scope_st = (r.get("scope_type") or r.get("scope_status") or "").upper()

            # 1. Check for role and decision-power statements -> roles register
            # Do not hijack commitments, dependencies, milestones, assumptions, or out-of-scope records
            protected_from_role_hijack = rec_cat in {
                "COMMITMENT", "COMMERCIAL_TERM", "CUSTOMER_DEPENDENCY", "CLIENT_RESPONSIBILITY",
                "MILESTONE", "OUT_OF_SCOPE", "ASSUMPTION", "PROJECT_WORK", "PHASE_DELIVERABLE",
            }
            has_decision_power = any(k in comb for k in [
                "powers to decide", "adequate powers", "decide on project",
                "signoff on project", "sign-off on project",
            ])
            is_role_title = any(re.search(pat, name.lower()) for pat in ROLE_TITLE_PATTERNS)
            if rec_cat == "ROLES_REGISTER" or (not protected_from_role_hijack and (has_decision_power or is_role_title)):
                r["record_category"] = "ROLES_REGISTER"
                r["work_item_eligible"] = False
                r["effort_dev_weeks"] = 0.0
                if name.lower() not in existing_role_names:
                    roles_additions.append({
                        "candidate_id": r.get("candidate_id"),
                        "name": name,
                        "role_title": name.split(" - ")[0].strip() if " - " in name else name,
                        "description": desc or name,
                        "role_type": "CLIENT" if any(k in comb for k in ["client", "sponsor", "business user"]) else "VENDOR",
                        "owner": "CLIENT" if any(k in comb for k in ["client", "sponsor", "business user"]) else "VENDOR",
                        "source_locator": r.get("source_locator"),
                        "source_quotation": r.get("source_quotation"),
                    })
                    existing_role_names.add(name.lower())
                continue

            # 2. Check for genuinely vague uncategorized statements -> pending review (P3)
            # Deterministic contract records, milestones, dependencies, commitments, and
            # already-qualified actionable deliverables must NEVER be flagged UNCERTAIN as "vague".
            deterministic_exempt_cats = {
                "ROLES_REGISTER", "CONTEXT", "CONTEXTUAL_INFORMATION", "METADATA",
                "CONTRACT_PERIOD_METADATA", "ENGAGEMENT_PERIOD", "MILESTONE",
                "CONTRACTUAL_CONDITION", "ASSUMPTION", "GOVERNANCE", "GOVERNANCE_OBLIGATION",
                "COMMITMENT", "COMMERCIAL_TERM", "CLIENT_RESPONSIBILITY",
                "CUSTOMER_DEPENDENCY", "PHASE_DELIVERABLE", "OUT_OF_SCOPE",
            }
            is_already_uncertain = (scope_st == "UNCERTAIN" or rec_cat == "PENDING_REVIEW")
            is_deterministic_or_valid_work = (
                rec_cat in deterministic_exempt_cats
                or scope_st == "OUT_OF_SCOPE"
                or (r.get("work_item_eligible") is True and len(comb.split()) >= 4)
            )
            if not is_already_uncertain and not is_deterministic_or_valid_work:
                tokens = set(re.findall(r"\b[A-Za-z]{3,}\b", comb))
                has_verb = bool(tokens.intersection(WORK_ACTIVITY_VERBS)) or any(
                    re.search(r"\b" + re.escape(v) + r"\b", comb)
                    for v in [
                        "create", "setup", "build", "manage", "provide", "update",
                        "verify", "support", "deliver", "show", "display", "send",
                        "track", "assign", "recommend", "reject", "delete", "download",
                        "edit", "approve", "post", "apply", "redirect", "prevent",
                        "digitize", "facilitate", "coordinate", "review", "resolve",
                    ]
                )
                has_noun = any(
                    n in comb
                    for n in [
                        "plan", "report", "screen", "portal", "view", "section", "model",
                        "page", "data", "integration", "manual", "code", "feature",
                        "document", "test", "milestone", "notification", "email", "form",
                        "access", "deployment", "transfer", "hosting", "training",
                        "sign-off", "signoff", "event", "requirement", "requisition",
                        "poll", "survey", "feedback", "suggestion", "footer", "security",
                        "message", "application", "license", "infrastructure", "cutover",
                        "hypercare", "handover",
                    ]
                )
                is_vague = (len(tokens) < 3 and not has_verb) or (not has_verb and not has_noun)
                if is_vague:
                    r["scope_type"] = "UNCERTAIN"
                    r["record_category"] = "PENDING_REVIEW"
                    r["review_status"] = "PENDING_REVIEW"
                    r["review_reason"] = "Vague contract statement lacking actionable verb or deliverable noun."
                    pending_review.append(r)
                    continue

            # 3. Umbrella records: zero effort, zero date
            is_umbrella = (
                r.get("umbrella") is True
                or r.get("is_umbrella") is True
                or any(re.search(pat, comb) for pat in GENERIC_METHODOLOGY_VERB_PATTERNS)
                or any(k in name.lower() for k in [
                    "solution components", "overview of services", "methodology overview",
                    "construct functionalities and reports", "portal services", "platform services"
                ])
            )
            if is_umbrella:
                r["umbrella"] = True
                r["is_umbrella"] = True
                r["effort_dev_weeks"] = 0.0
                r["estimated_effort_dev_weeks"] = 0.0
                r["predicted_start_date"] = None
                r["predicted_deadline"] = None
                r["estimated_deadline"] = None
                r["date_provenance"] = "NONE"

            # 4. Deduplicate near-identical records across sections (merge evidence quotes)
            norm_key = re.sub(r"[^a-z0-9]", "", name.lower())
            heading_ctx = str(r.get("source_section") or r.get("section") or "").lower()
            composite_key = f"{norm_key[:40]}_{heading_ctx[:20]}"

            matched_existing = None
            if composite_key in seen_normalized_keys:
                matched_existing = seen_normalized_keys[composite_key]
            else:
                # Fuzzy check against existing items in same section
                for k, prev_rec in seen_normalized_keys.items():
                    prev_name = prev_rec.get("name", "").lower()
                    if difflib.SequenceMatcher(None, name.lower(), prev_name).ratio() > 0.90:
                        matched_existing = prev_rec
                        break

            if matched_existing:
                # Merge evidence quotes and locators, keeping canonical primary
                prev_quotes = matched_existing.get("source_quotation") or ""
                new_quote = r.get("source_quotation") or r.get("evidence_text") or ""
                if new_quote and new_quote not in prev_quotes:
                    matched_existing["source_quotation"] = f"{prev_quotes}; [Also in {r.get('source_section', 'Section')}]: {new_quote}"

                prev_locs = matched_existing.get("source_locator") or ""
                new_loc = r.get("source_locator") or ""
                if new_loc and new_loc not in prev_locs:
                    matched_existing["source_locator"] = f"{prev_locs}, {new_loc}"
                continue

            seen_normalized_keys[composite_key] = r
            cleaned_records.append(r)

        return cleaned_records, pending_review, roles_additions

    @classmethod
    def build_work_packages(
        cls,
        work_items: List[Dict[str, Any]],
        phases: Optional[List[Dict[str, Any]]] = None,
    ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        """
        Groups in-scope PROJECT_WORK and PHASE_DELIVERABLE items into structured Work Packages.
        Guarantees every child belongs to EXACTLY ONE package.
        
        Returns:
            (work_packages_list, updated_work_items_with_parent_refs)
        """
        phases_list = phases or []
        phase_map: Dict[str, Dict[str, Any]] = {}
        for p in phases_list:
            p_name = p.get("name") or p.get("phase_name") or "BUILD"
            phase_map[p_name.upper()] = p

        # Buckets for grouping
        # Key: (package_id, package_name, module_name, phase_name, package_type)
        package_buckets: Dict[Tuple[str, str, str, str, str], List[Dict[str, Any]]] = {}

        for item in work_items:
            name = item.get("name") or item.get("item_name") or ""
            comb = f"{name} {item.get('description', '')}".lower()
            assigned_phase = (item.get("phase") or item.get("target_phase") or "BUILD").upper()

            # 1. Check if item matches a Cross-Cutting Phase Package
            matched_cross_pkg = None
            for cp in CROSS_CUTTING_PHASE_PACKAGES:
                if any(kw in comb for kw in cp["keywords"]):
                    matched_cross_pkg = cp
                    break

            if matched_cross_pkg:
                pkg_id = matched_cross_pkg["package_id"]
                pkg_name = matched_cross_pkg["name"]
                pkg_mod = "Cross-Cutting"
                pkg_ph = matched_cross_pkg["phase"]
                pkg_type = "CROSS_CUTTING_PHASE"
            else:
                # 2. Derive Module and Feature Family
                # Module: derived generically from title prefix (e.g. 'Internal Job Posting - X' -> 'Internal Job Posting')
                # or section heading
                if " - " in name:
                    mod_candidate = name.split(" - ")[0].strip()
                    feature_tail = name.split(" - ", 1)[1].strip()
                elif " – " in name:
                    mod_candidate = name.split(" – ")[0].strip()
                    feature_tail = name.split(" – ", 1)[1].strip()
                else:
                    mod_candidate = item.get("source_section") or "Core Application"
                    feature_tail = name

                # Detect feature family from actor-view pattern or functional domain
                view_match = ACTOR_VIEW_PATTERN.search(feature_tail) or ACTOR_VIEW_PATTERN.search(name)
                if view_match:
                    feature_fam = view_match.group(0).strip()
                elif any(k in feature_tail.lower() for k in ["admin", "administrator"]):
                    feature_fam = "Admin View"
                elif any(k in feature_tail.lower() for k in ["applicant", "candidate", "job seeker"]):
                    feature_fam = "Applicant View"
                elif any(k in feature_tail.lower() for k in ["employee", "staff"]):
                    feature_fam = "Employee View"
                elif any(k in feature_tail.lower() for k in ["report", "analytics", "dashboard"]):
                    feature_fam = "Reporting & Analytics"
                elif any(k in feature_tail.lower() for k in ["notification", "email", "alert"]):
                    feature_fam = "Notifications & Reminders"
                else:
                    feature_fam = "General Features"

                safe_mod_slug = re.sub(r"[^a-z0-9]", "_", mod_candidate.lower()).strip("_")[:20]
                safe_fam_slug = re.sub(r"[^a-z0-9]", "_", feature_fam.lower()).strip("_")[:20]
                pkg_id = f"wp_{safe_mod_slug}_{safe_fam_slug}"
                pkg_name = f"{mod_candidate}: {feature_fam}"
                pkg_mod = mod_candidate
                pkg_ph = assigned_phase
                pkg_type = "MODULE_FEATURE"

            bucket_key = (pkg_id, pkg_name, pkg_mod, pkg_ph, pkg_type)
            package_buckets.setdefault(bucket_key, []).append(item)

        # Build output Work Packages and attach parent references to child items
        work_packages: List[Dict[str, Any]] = []
        updated_work_items: List[Dict[str, Any]] = []

        for (p_id, p_name, p_mod, p_ph, p_type), children in package_buckets.items():
            child_ids = [c.get("candidate_id") for c in children if c.get("candidate_id")]
            total_effort = round(sum(float(c.get("effort_dev_weeks") or c.get("estimated_effort_dev_weeks") or 0.0) for c in children), 2)
            
            # Start and End dates for the package window
            starts = [c.get("predicted_start_date") or c.get("estimated_start_date") for c in children if (c.get("predicted_start_date") or c.get("estimated_start_date"))]
            ends = [c.get("predicted_deadline") or c.get("estimated_deadline") or c.get("deadline") for c in children if (c.get("predicted_deadline") or c.get("estimated_deadline") or c.get("deadline"))]

            pkg_start = min(starts) if starts else None
            pkg_end = max(ends) if ends else None

            # Progress rollup
            progress_values = [float(c.get("percent_complete") or c.get("progress_percent") or 0.0) for c in children]
            avg_progress = round(sum(progress_values) / max(1, len(progress_values)), 1) if progress_values else 0.0

            # Package status
            if avg_progress >= 100.0:
                pkg_status = "COMPLETED"
            elif any(c.get("schedule_status") == "OVERDUE" or c.get("is_overdue") for c in children):
                pkg_status = "DELAYED"
            elif any(c.get("schedule_status") == "AT_RISK" for c in children):
                pkg_status = "AT_RISK"
            else:
                pkg_status = "ON_TRACK"

            pkg_dict = {
                "package_id": p_id,
                "name": p_name,
                "module": p_mod,
                "phase": p_ph,
                "package_type": p_type,
                "start_date": pkg_start,
                "end_date": pkg_end,
                "window": f"{pkg_start} to {pkg_end}" if (pkg_start and pkg_end) else "Phase Window",
                "effort_dev_weeks": total_effort,
                "child_count": len(children),
                "child_item_ids": child_ids,
                "progress_percent": avg_progress,
                "status": pkg_status,
                "owner": "Vendor Project Team",
            }
            work_packages.append(pkg_dict)

            # Update children with parent references and guarantee exactly one package
            for child in children:
                c_copy = dict(child)
                c_copy["parent_work_package_id"] = p_id
                c_copy["work_package_name"] = p_name
                c_copy["work_package_module"] = p_mod
                updated_work_items.append(c_copy)

        return work_packages, updated_work_items

    @classmethod
    def place_items_in_phase_windows(
        cls,
        work_items: List[Dict[str, Any]],
        project_phases: List[Dict[str, Any]],
        contract_start: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """
        Enforces phase-bound placement (Fix 3):
        - Places items inside their assigned phase window based on taxonomy keywords.
        - Labels dates as AI_ESTIMATED estimates.
        - Sets exceeds_phase_window = True and date_out_of_window = True if an item's
          predicted deadline extends past its phase window.
        """
        if not project_phases:
            return work_items

        phase_by_name: Dict[str, Dict[str, Any]] = {}
        for p in project_phases:
            nm = (p.get("phase_name") or p.get("name") or "").upper()
            phase_by_name[nm] = p

        placed_items = []
        for it in work_items:
            item = dict(it)
            assigned_phase = str(item.get("assigned_phase") or item.get("phase") or "BUILD").upper()
            
            # Find phase boundaries
            phase_info = phase_by_name.get(assigned_phase)
            if not phase_info:
                # Try partial match (e.g. 'ASSESSMENT' in 'ASSESSMENT AND IMPLEMENTATION')
                for ph_k, ph_v in phase_by_name.items():
                    if assigned_phase in ph_k or ph_k in assigned_phase:
                        phase_info = ph_v
                        break

            if phase_info:
                p_start_str = phase_info.get("start_date")
                p_end_str = phase_info.get("end_date")
                item["phase_window_start"] = p_start_str
                item["phase_window_end"] = p_end_str

                if not item.get("predicted_start_date"):
                    item["predicted_start_date"] = p_start_str or contract_start
                if not item.get("predicted_deadline"):
                    item["predicted_deadline"] = item.get("estimated_deadline") or p_end_str
                if not item.get("date_provenance"):
                    item["date_provenance"] = "AI_ESTIMATED"

                pred_end = item.get("predicted_deadline") or item.get("estimated_deadline")
                if pred_end and p_end_str:
                    try:
                        p_end_dt = datetime.strptime(str(p_end_str)[:10], "%Y-%m-%d").date()
                        i_end_dt = datetime.strptime(str(pred_end)[:10], "%Y-%m-%d").date()
                        if i_end_dt > p_end_dt:
                            item["exceeds_phase_window"] = True
                            item["date_out_of_window"] = True
                        else:
                            item["exceeds_phase_window"] = False
                            item["date_out_of_window"] = False
                    except Exception:
                        item["exceeds_phase_window"] = False
                        item["date_out_of_window"] = False
            else:
                item["predicted_start_date"] = item.get("predicted_start_date") or contract_start or (project_phases[0].get("start_date") if project_phases else None)
                item["predicted_deadline"] = item.get("predicted_deadline") or item.get("estimated_deadline") or (project_phases[-1].get("end_date") if project_phases else None)
                item["date_provenance"] = item.get("date_provenance") or "AI_ESTIMATED"
                item["exceeds_phase_window"] = False
                item["date_out_of_window"] = False

            placed_items.append(item)

        return placed_items

        return placed_items
