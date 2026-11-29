"""
Leading-Indicator Alert Engine — Proactive Project Risk Synthesis
================================================================

Part C Implementation per Engineering Remediation Specification:
- Runs on every MoM upload after activity extraction.
- Reference date is always the MoM's document date (NEVER the server clock, except C6).
- All thresholds are configurable (lead_window_days=7, progress_tolerance=0.20, etc.).
- Evaluates C1 (Work Item at Risk), C2 (Client Dependency Overdue/Due Soon),
  C3 (Milestone at Risk), C4 (Forecast Slip), C5 (Commitment Health),
  C6 (Stale Data), C7 (Scope Creep), and C8 (Alert Quality & Lifecycle).
- Suppresses C1 alerts on items blocked by unmet client dependencies (owner CLIENT).
- Deduplicates across MoMs by (type, subject), escalates worsened situations,
  and auto-resolves when completion evidence arrives.
"""

from __future__ import annotations

import json
import os
import re
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple, Set

from core.baseline_config import CAPACITY_UTILISATION
from services.entity_resolver import (
    normalize_entity_name,
    _clean_baseline_name,
    _extract_short_title_aliases,
    _token_overlap,
)
from services.deadline_inference_service import DeadlineInferenceService


class LeadingIndicatorEngine:
    # Config defaults
    DEFAULT_LEAD_WINDOW_DAYS = 7
    DEFAULT_PROGRESS_TOLERANCE = 0.20
    DEFAULT_MIN_ALERT_CONFIDENCE = 0.40
    DEFAULT_MILESTONE_HORIZON_DAYS = 21
    DEFAULT_STALE_CADENCE_DAYS = 14
    DEFAULT_COOLDOWN_HOURS = 24
    DEFAULT_DEVELOPERS = 5
    DEFAULT_UTILISATION = CAPACITY_UTILISATION

    # In-memory cooldown cache for alerts emailed within cooldown window (used as fallback when db_cursor is None):
    # { (project_id, subject): last_sent_dt }
    _EMAIL_COOLDOWN_CACHE: Dict[Tuple[int, str], datetime] = {}

    @classmethod
    def extract_document_date(cls, mom_data: Dict[str, Any], doc_text: str = "") -> Optional[date]:
        """
        Extracts the MoM's own date (reference date) from metadata or document text.
        Returns None if not detected (derived dynamically from contract elsewhere).
        NEVER uses server clock.
        """
        # 1. From mom_data explicit fields
        for field in ("document_date", "meeting_date", "mom_date", "date"):
            val = mom_data.get(field)
            if val:
                try:
                    return datetime.strptime(str(val)[:10], "%Y-%m-%d").date()
                except Exception:
                    pass

        # 2. From document text regex patterns
        patterns = [
            r'Meeting Date\s*:\s*(\d{4}-\d{2}-\d{2})',
            r'Date\s*:\s*(\d{4}-\d{2}-\d{2})',
            r'Meeting Date\s*:\s*(\d{1,2}(?:st|nd|rd|th)?\s+[A-Za-z]+\s+\d{4})',
            r'Date\s*:\s*(\d{1,2}(?:st|nd|rd|th)?\s+[A-Za-z]+\s+\d{4})',
            r'(\d{4}-\d{2}-\d{2})',
        ]
        for pat in patterns:
            m = re.search(pat, doc_text, re.IGNORECASE)
            if m:
                raw_d = m.group(1)
                # Try iso
                try:
                    return datetime.strptime(raw_d, "%Y-%m-%d").date()
                except Exception:
                    pass
                # Try wordy date (e.g. 29 January 2027)
                clean_d = re.sub(r'(\d+)(st|nd|rd|th)', r'\1', raw_d)
                for fmt in ("%d %B %Y", "%d %b %Y", "%B %d, %Y"):
                    try:
                        return datetime.strptime(clean_d.strip(), fmt).date()
                    except Exception:
                        pass

        # Return None if no document date found in text or metadata
        return None

    @classmethod
    def evaluate(
        cls,
        project_id: int,
        document_id: int,
        document_text: str,
        document_date: Optional[date] = None,
        db_cursor = None,
        extracted_activities: Optional[List[Dict[str, Any]]] = None,
        plan_snapshot: Optional[Dict[str, Any]] = None,
        server_date: Optional[date] = None,
        stakeholders: Optional[List[Dict[str, Any]]] = None,
        config: Optional[Dict[str, Any]] = None,
        reconciliation_results: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        """
        Runs the leading-indicator evaluation on an MoM upload.
        """
        cfg = config or {}
        lead_window_days = cfg.get("lead_window_days", cls.DEFAULT_LEAD_WINDOW_DAYS)
        progress_tol = cfg.get("progress_tolerance", cls.DEFAULT_PROGRESS_TOLERANCE)
        min_conf = cfg.get("min_alert_confidence", cls.DEFAULT_MIN_ALERT_CONFIDENCE)
        ms_horizon_days = cfg.get("milestone_horizon_days", cls.DEFAULT_MILESTONE_HORIZON_DAYS)
        stale_cadence_days = cfg.get("stale_cadence_days", cls.DEFAULT_STALE_CADENCE_DAYS)
        cooldown_hours = cfg.get("cooldown_hours", cls.DEFAULT_COOLDOWN_HOURS)

        # 1. Load latest Plan (Approved or Provisional)
        from services.project_plan_service import ProjectPlanService
        if not plan_snapshot:
            plan_res = ProjectPlanService.get_latest_plan(db_cursor, project_id)
            plan_snapshot = plan_res.get("plan", {})
            is_provisional = plan_res.get("is_provisional", False)
        else:
            is_provisional = plan_snapshot.get("is_provisional", False)

        work_items = plan_snapshot.get("work_items", [])
        client_deps = plan_snapshot.get("client_dependencies", [])
        milestones = plan_snapshot.get("milestones", [])
        commitments = plan_snapshot.get("commitments", [])

        # Read developer headcount dynamically from plan_snapshot / config
        plan_team = plan_snapshot.get("team") or plan_snapshot.get("team_allocation") or {}
        plan_facts = plan_snapshot.get("timeline_facts") or {}
        dev_val = (
            cfg.get("developers")
            or plan_team.get("developers")
            or plan_facts.get("headcount", {}).get("developers")
            or cls.DEFAULT_DEVELOPERS
        )
        try:
            devs = int(dev_val)
        except Exception:
            devs = cls.DEFAULT_DEVELOPERS
        utilisation = cfg.get("utilisation", cls.DEFAULT_UTILISATION)

        # Contract dates (derived strictly from plan_snapshot, NO hardcoded fallbacks)
        c_info = plan_snapshot.get("contract", {})
        c_start_val = c_info.get("start_date") or c_info.get("contract_start_date")
        c_end_val = c_info.get("end_date") or c_info.get("contract_end_date")
        c_start_dt: Optional[date] = None
        c_end_dt: Optional[date] = None
        if c_start_val:
            try:
                c_start_dt = datetime.strptime(str(c_start_val)[:10], "%Y-%m-%d").date()
            except Exception:
                pass
        if c_end_val:
            try:
                c_end_dt = datetime.strptime(str(c_end_val)[:10], "%Y-%m-%d").date()
            except Exception:
                pass

        # 2. Determine MoM Reference Date (NEVER server clock)
        if not document_date:
            document_date = cls.extract_document_date({}, document_text)
        if not document_date and c_start_dt:
            document_date = c_start_dt
        if document_date and isinstance(document_date, datetime):
            document_date = document_date.date()

        # 3. Match evidence from MoM activities against Work Items & Client Dependencies
        activities = extracted_activities or []
        doc_lower = document_text.lower()

        cls._match_mom_evidence(
            doc_date=document_date,
            doc_text=doc_lower,
            activities=activities,
            work_items=work_items,
            client_deps=client_deps,
            milestones=milestones,
        )

        generated_alerts: List[Dict[str, Any]] = []
        blocked_by_client_ids: Set[str] = set()

        # ── C2. CLIENT DEPENDENCY OVERDUE OR DUE SOON ──
        if document_date:
            for dep in client_deps:
                req_by_str = dep.get("required_by")
                if not req_by_str:
                    continue
                try:
                    req_by_dt = datetime.strptime(str(req_by_str)[:10], "%Y-%m-%d").date()
                except Exception:
                    continue

                is_received = (dep.get("status") == "RECEIVED")
                if not is_received:
                    days_until_req = (req_by_dt - document_date).days
                    if days_until_req <= lead_window_days:
                        # Gated work items
                        gated_ids = dep.get("gated_items", [])
                        for gid in gated_ids:
                            blocked_by_client_ids.add(gid)

                        # Find earliest gated item put at risk
                        first_gated = next((w for w in work_items if w["id"] in gated_ids), None)
                        first_gated_name = first_gated["name"] if first_gated else "downstream deliverables"

                        is_overdue = (days_until_req < 0)
                        sev = "CRITICAL" if is_overdue else "HIGH"
                        c_type = "CLIENT_DEPENDENCY_OVERDUE" if is_overdue else "CLIENT_DEPENDENCY_DUE_SOON"

                        dep_name = dep.get("name", "Client Prerequisite")
                        dtype = dep.get("dependency_type", "ENVIRONMENT_ACCESS")
                        gated_count = len(gated_ids)

                        what_str = f"Client dependency '{dep_name}' ({dtype}) is {abs(days_until_req)} days overdue" if is_overdue else f"Client dependency '{dep_name}' ({dtype}) is due in {days_until_req} days"
                        why_str = f"Required by {req_by_str} to unblock vendor delivery. No evidence of fulfillment in MoM dated {document_date}. Puts '{first_gated_name}' ({gated_count} gated items) at immediate delivery risk."

                        alert_entry = {
                            "alert_type": "CLIENT_DEPENDENCY_OVERDUE_OR_DUE_SOON",
                            "subtype": c_type,
                            "subject": f"Client Dependency: {dep_name}",
                            "title": f"Client Dependency: {dep_name}",
                            "what": what_str,
                            "why": why_str,
                            "evidence_quote": dep.get("evidence") or f"MoM dated {document_date}: Dependency not yet fulfilled",
                            "evidence_date": str(document_date),
                            "owner": "CLIENT",
                            "problem_date": req_by_str,
                            "severity": sev,
                            "risk_score": 85 if is_overdue else 70,
                            "confidence": 0.90,
                            "gated_items": gated_ids,
                            "first_gated_name": first_gated_name,
                            "recommended_action": f"Escalate immediately to Client Engagement Sponsor to furnish {dep_name} before {req_by_str} to prevent contractual milestone slip.",
                        }
                        generated_alerts.append(alert_entry)

        # Mark gated work items as blocked_by_client
        for wi in work_items:
            if wi["id"] in blocked_by_client_ids:
                wi["blocked_by_client"] = True

        # ── C1. WORK ITEM AT RISK ──
        if document_date:
            for wi in work_items:
                # RULE: Skip items blocked by an unmet client dependency (alert goes to dependency, owner CLIENT)
                if wi.get("blocked_by_client"):
                    continue

                # Skip completed items
                if wi.get("status") == "COMPLETED" or wi.get("percent_complete", 0) >= 100.0:
                    continue

                p_start_str = wi.get("planned_start")
                p_end_str = wi.get("planned_end")
                if not p_start_str or not p_end_str:
                    continue
                try:
                    p_start_dt = datetime.strptime(str(p_start_str)[:10], "%Y-%m-%d").date()
                    p_end_dt = datetime.strptime(str(p_end_str)[:10], "%Y-%m-%d").date()
                except Exception:
                    continue

                pct = wi.get("percent_complete", 0.0)
                status = wi.get("status", "NOT_STARTED")

                # Calculate expected progress
                tot_days = max(1, (p_end_dt - p_start_dt).days)
                elap_days = (document_date - p_start_dt).days
                if elap_days <= 0:
                    exp_pct = 0.0
                else:
                    exp_pct = min(1.0, elap_days / tot_days)

                days_to_end = (p_end_dt - document_date).days

                # Fire condition A: Planned start passed with no evidence of work
                fire_start_missed = (document_date >= p_start_dt and status in ("NOT_STARTED", "UNKNOWN") and pct == 0.0)
                # Fire condition B: Approaching planned end with slow or no progress
                fire_end_approaching = (days_to_end <= lead_window_days and (status in ("NOT_STARTED", "UNKNOWN") or (pct / 100.0) < (exp_pct - progress_tol)))

                if fire_start_missed or fire_end_approaching:
                    is_est = wi.get("is_estimated", True)
                    date_conf = wi.get("date_confidence", 0.85)

                    # Severity scaling: softened for estimated dates
                    if days_to_end < 0:
                        sev = "CRITICAL"
                        score = 90
                    elif not is_est:
                        sev = "HIGH"
                        score = int(75 * date_conf)
                    else:
                        sev = "MEDIUM"
                        score = int(60 * date_conf)

                    exp_pct_label = int(exp_pct * 100)
                    pct_label = int(pct)
                    est_tag = " (Date was estimated based on historical/AI inference)" if is_est else ""

                    alert_entry = {
                        "alert_type": "WORK_ITEM_AT_RISK",
                        "subject": f"Work Item at Risk: {wi['name']}",
                        "title": f"Work Item at Risk: {wi['name']}",
                        "what": f"Work item '{wi['name']}' may miss {p_end_str}; expected {exp_pct_label}%, evidence shows {pct_label}%.{est_tag}",
                        "why": f"Planned end date is {p_end_str} (in {days_to_end} days). Current progress is {pct_label}% vs planned expectation of {exp_pct_label}%.",
                        "evidence_quote": f"MoM evidence as of {document_date}: status is {status}, completion is {pct_label}%.",
                        "evidence_date": str(document_date),
                        "owner": "VENDOR",
                        "problem_date": p_end_str,
                        "severity": sev,
                        "risk_score": score,
                        "confidence": date_conf,
                        "work_item_id": wi["id"],
                        "is_estimated": is_est,
                        "recommended_action": f"Reassign additional developer capacity to '{wi['name']}' or re-sequence non-dependent deliverables.",
                    }
                    generated_alerts.append(alert_entry)

        # ── C3. MILESTONE AT RISK ──
        if document_date:
            for ms in milestones:
                if ms.get("status") in ("COMPLETED", "RESOLVED", "SIGNED_OFF"):
                    continue
                ms_date_str = ms.get("target_date")
                if not ms_date_str:
                    continue
                try:
                    ms_dt = datetime.strptime(str(ms_date_str)[:10], "%Y-%m-%d").date()
                except Exception:
                    continue

                days_to_ms = (ms_dt - document_date).days
                if days_to_ms <= ms_horizon_days:
                    gating_ids = set(ms.get("gating_items", []))
                    gating_wis = [w for w in work_items if w["id"] in gating_ids]
                    if not gating_wis:
                        gating_wis = [w for w in work_items if str(w.get("planned_end", "")) <= ms_date_str]

                    open_wis = [w for w in gating_wis if w.get("percent_complete", 0.0) < 100.0]
                    if open_wis:
                        rem_effort = sum(w.get("effort_dev_weeks", 1.0) * (1.0 - w.get("percent_complete", 0.0) / 100.0) for w in open_wis)
                        weeks_left = max(0.1, days_to_ms / 7.0)
                        available_capacity = devs * utilisation * weeks_left

                        if rem_effort > available_capacity or days_to_ms < 0:
                            overrun_weeks = max(0.2, (rem_effort - available_capacity) / (devs * utilisation))
                            slip_days = max(1, int(overrun_weeks * 5))
                            fee_str = str(ms.get("payment_amount") or "Contractual Deliverable Sign-off")

                            sev = "CRITICAL" if days_to_ms < 0 else "HIGH"
                            open_names = [w["name"] for w in open_wis[:4]]
                            more_count = len(open_wis) - len(open_names)
                            open_names_str = ", ".join(open_names) + (f" (+{more_count} more)" if more_count > 0 else "")

                            alert_entry = {
                                "alert_type": "MILESTONE_AT_RISK",
                                "subject": f"Milestone at Risk: {ms['name']}",
                                "title": f"Milestone at Risk: {ms['name']}",
                                "what": f"Milestone '{ms['name']}' at risk of {slip_days}-day slip; {len(open_wis)} gating item(s) open. Fee at stake: {fee_str}.",
                                "why": f"Target date is {ms_date_str}. Open gating items: {open_names_str}. Remaining effort ({round(rem_effort, 1)} dev-weeks) exceeds available team capacity ({round(available_capacity, 1)} dev-weeks).",
                                "evidence_quote": f"MoM dated {document_date}: {len(open_wis)} dependent items incomplete before milestone deadline.",
                                "evidence_date": str(document_date),
                                "owner": "VENDOR",
                                "problem_date": ms_date_str,
                                "severity": sev,
                                "risk_score": 90 if days_to_ms < 0 else 80,
                                "confidence": 0.88,
                                "milestone_id": ms.get("id"),
                                "open_gating_items": [w["id"] for w in open_wis],
                                "forecast_slip_days": slip_days,
                                "payment_amount": fee_str,
                                "recommended_action": f"Review open gating deliverables ({open_names_str}) and adjust sprint priority to avoid milestone breach.",
                            }
                            generated_alerts.append(alert_entry)

        # ── C4. FORECAST SLIP (Capacity) ──
        if document_date and c_end_dt:
            open_items_all = [w for w in work_items if w.get("percent_complete", 0.0) < 100.0]
            if open_items_all:
                total_rem_effort = sum(w.get("effort_dev_weeks", 1.0) * (1.0 - w.get("percent_complete", 0.0) / 100.0) for w in open_items_all)
                weeks_to_contract_end = max(0.1, (c_end_dt - document_date).days / 7.0)
                total_capacity = devs * utilisation * weeks_to_contract_end

                if total_rem_effort > total_capacity:
                    overrun_w = (total_rem_effort - total_capacity) / (devs * utilisation)
                    forecast_end_dt = c_end_dt + timedelta(days=int(overrun_w * 7))

                    alert_entry = {
                        "alert_type": "FORECAST_SLIP",
                        "subject": "Project-Wide Capacity Overrun: Forecast Slip",
                        "title": "Project-Wide Capacity Overrun: Forecast Slip",
                        "what": f"Project forecast completion slipping to {forecast_end_dt} (overrun: {round(overrun_w, 1)} dev-weeks). Capacity shortfall detected.",
                        "why": f"Total remaining work ({round(total_rem_effort, 1)} dev-weeks) exceeds remaining delivery capacity ({round(total_capacity, 1)} dev-weeks) until contract end date {c_end_dt}.",
                        "evidence_quote": f"Capacity model recomputed as of MoM date {document_date}.",
                        "evidence_date": str(document_date),
                        "owner": "VENDOR",
                        "problem_date": str(forecast_end_dt),
                        "severity": "HIGH",
                        "risk_score": 75,
                        "confidence": 0.85,
                        "forecast_completion_date": str(forecast_end_dt),
                        "overrun_dev_weeks": round(overrun_w, 1),
                        "recommended_action": "Evaluate staff augmentation or seek Change Request to extend contract completion window.",
                    }
                    generated_alerts.append(alert_entry)

                    # Update live forecast dates in plan
                    for wi in open_items_all:
                        wi["forecast_end"] = str(forecast_end_dt)

        # ── C5. COMMITMENT HEALTH ──
        for comm in commitments:
            c_name = comm.get("name") or comm.get("title") or "Commitment"
            c_type = (comm.get("commitment_type") or "").upper()
            c_freq = (comm.get("frequency") or "").upper()
            comm_l = c_name.lower()

            is_governance = any(k in comm_l for k in ("weekly", "steering", "report", "stakeholder", "governance"))
            is_trigger_sla = (c_type == "TRIGGER_BASED" or "feedback" in comm_l or "sla" in comm_l)

            if is_governance:
                # Governance silence protection: ONLY alert if explicitly missed / cancelled / postponed
                explicit_negatives = ("missed", "cancelled", "canceled", "postponed", "deferred", "not held", "did not take place")
                has_explicit_miss = any(neg in doc_lower for neg in explicit_negatives) and any(kw in doc_lower for kw in ("meeting", "steering", "report", "call"))
                if has_explicit_miss:
                    alert_entry = {
                        "alert_type": "COMMITMENT_HEALTH",
                        "subtype": "GOVERNANCE_MISSED",
                        "subject": f"Governance Commitment Missed: {c_name}",
                        "title": f"Governance Commitment Missed: {c_name}",
                        "what": f"Governance commitment '{c_name}' was explicitly reported as missed or postponed.",
                        "why": f"MoM text dated {document_date} notes regular governance interaction was cancelled or postponed.",
                        "evidence_quote": f"MoM evidence as of {document_date}",
                        "evidence_date": str(document_date) if document_date else "",
                        "owner": comm.get("owner", "JOINT"),
                        "problem_date": str(document_date) if document_date else "",
                        "severity": "MEDIUM",
                        "risk_score": 50,
                        "confidence": 0.90,
                        "recommended_action": f"Reschedule {c_name} promptly to ensure stakeholder alignment and contractual compliance.",
                    }
                    generated_alerts.append(alert_entry)
            elif is_trigger_sla:
                # Trigger-based SLAs (e.g. 3-day feedback deemed acceptance)
                if "submitted" in doc_lower or "shared for review" in doc_lower or "shared for client review" in doc_lower:
                    sla_working_days = 3
                    if comm.get("sla_days") or comm.get("working_days"):
                        try:
                            sla_working_days = int(comm.get("sla_days") or comm.get("working_days"))
                        except Exception:
                            sla_working_days = 3
                    sla_deadline = DeadlineInferenceService.add_working_days(document_date, sla_working_days) if document_date else None
                    alert_entry = {
                        "alert_type": "COMMITMENT_HEALTH",
                        "subtype": "TRIGGER_SLA_ACTIVE",
                        "subject": f"SLA Clock Active: {c_name}",
                        "title": f"SLA Clock Active: {c_name}",
                        "what": f"Deliverable submission evidenced; {sla_working_days}-working-day review clock initiated under '{c_name}'.",
                        "why": f"Submitted on {document_date}. If client feedback is not provided within {sla_working_days} working days, deemed acceptance applies.",
                        "evidence_quote": f"MoM evidence as of {document_date}: deliverable submitted for review.",
                        "evidence_date": str(document_date) if document_date else "",
                        "owner": "CLIENT",
                        "problem_date": str(sla_deadline) if sla_deadline else "",
                        "severity": "LOW",
                        "risk_score": 30,
                        "confidence": 0.95,
                        "recommended_action": "Log formal delivery submission and notify Client SPOC of deemed acceptance deadline.",
                    }
                    generated_alerts.append(alert_entry)

        # ── C6. STALE PROJECT DATA ──
        # Evaluated against server clock as explicit exception
        today = server_date or date.today()
        if document_date:
            days_since_mom = (today - document_date).days
            if days_since_mom > stale_cadence_days:
                alert_entry = {
                    "alert_type": "STALE_DATA",
                    "subject": "Stale Project Data: No Recent MoM Upload",
                    "title": "Stale Project Data: No Recent MoM Upload",
                    "what": f"Evaluated against server clock as of {today}: no MoM processed since {document_date} (exceeds {stale_cadence_days}-day cadence). Forecasts may be out of date.",
                    "why": f"{days_since_mom} calendar days have elapsed without progress updates. Active delivery tracking requires regular status reporting.",
                    "evidence_quote": f"Server date check: last MoM processed was dated {document_date}.",
                    "evidence_date": str(today),
                    "owner": "PMO / Engagement Manager",
                    "problem_date": str(today),
                    "severity": "MEDIUM",
                    "risk_score": 45,
                    "confidence": 1.0,
                    "recommended_action": "Request updated Meeting Minutes or Weekly Status Report from the engagement team.",
                }
                generated_alerts.append(alert_entry)

        # ── C7. SCOPE CREEP ──
        out_of_scope_records = plan_snapshot.get("out_of_scope_records") or []
        seen_scope_creep_subjects: Set[str] = set()

        # A. Check extracted activities against explicit contractual exclusions
        for act in activities:
            act_text = (act.get("name") or act.get("activity") or act.get("description") or "").lower()
            act_raw_name = act.get("name") or act.get("activity") or act.get("description") or "Unenumerated Request"
            # Check for matches against explicit exclusions
            matched_oos = None
            for oos in out_of_scope_records:
                oos_name = (oos.get("name") or "").lower()
                if oos_name and (oos_name in act_text or act_text in oos_name):
                    matched_oos = oos
                    break

            has_cr = "change request" in act_text or "approved cr" in act_text or "cr-" in act_text
            subject = f"Scope Creep Risk: {act_raw_name}"

            if matched_oos and not has_cr:
                if subject not in seen_scope_creep_subjects:
                    seen_scope_creep_subjects.add(subject)
                    alert_entry = {
                        "alert_type": "SCOPE_CREEP",
                        "subject": subject,
                        "title": subject,
                        "what": f"Work requested on '{act_raw_name}' matches contractual exclusion '{matched_oos.get('name')}'.",
                        "why": f"Contract states: '{matched_oos.get('reason_for_exclusion', 'Contractual exclusion clause')}'. No approved Change Request cited.",
                        "evidence_quote": act.get("raw_text") or act.get("description") or act.get("name"),
                        "evidence_date": str(document_date) if document_date else "",
                        "owner": "CLIENT",
                        "problem_date": str(document_date) if document_date else "",
                        "severity": "HIGH",
                        "risk_score": 75,
                        "confidence": 0.92,
                        "recommended_action": "Issue formal Change Request and fee estimate before commencing any excluded work.",
                    }
                    generated_alerts.append(alert_entry)
            elif (act.get("is_out_of_scope") or act.get("risk_category") == "SCOPE_CREEP") and not has_cr:
                # Flagged by activity extraction as out of scope under blanket exclusion
                if subject not in seen_scope_creep_subjects:
                    seen_scope_creep_subjects.add(subject)
                    alert_entry = {
                        "alert_type": "SCOPE_CREEP",
                        "subject": subject,
                        "title": subject,
                        "what": f"Work requested on '{act_raw_name}' is not covered under agreed scope.",
                        "why": act.get("reasoning") or "Activity not mentioned in baseline scope; blanket exclusion applies without approved Change Request.",
                        "evidence_quote": act.get("raw_text") or act.get("description") or act.get("name"),
                        "evidence_date": str(document_date) if document_date else "",
                        "owner": "CLIENT",
                        "problem_date": str(document_date) if document_date else "",
                        "severity": "HIGH",
                        "risk_score": act.get("risk_score") or 75,
                        "confidence": 0.88,
                        "recommended_action": "Issue formal Change Request and fee estimate before commencing any excluded work.",
                    }
                    generated_alerts.append(alert_entry)

        # B. Check reconciliation results for unenumerated out-of-scope requests (blanket exclusion clauses)
        for rec in (reconciliation_results or []):
            if rec.get("is_out_of_scope") or rec.get("risk_category") == "SCOPE_CREEP":
                rec_name = rec.get("item_name") or rec.get("name") or rec.get("activity") or "Unenumerated Request"
                subject = f"Scope Creep Risk: {rec_name}"
                if subject not in seen_scope_creep_subjects:
                    seen_scope_creep_subjects.add(subject)
                    alert_entry = {
                        "alert_type": "SCOPE_CREEP",
                        "subject": subject,
                        "title": subject,
                        "what": f"Work requested on '{rec_name}' was flagged as out-of-scope by reconciliation analysis.",
                        "why": rec.get("description") or rec.get("reasoning") or "Contractual baseline excludes all non-enumerated activities without an approved Change Request.",
                        "evidence_quote": rec.get("evidence_text") or rec.get("description") or rec_name,
                        "evidence_date": str(document_date) if document_date else "",
                        "owner": "CLIENT",
                        "problem_date": str(document_date) if document_date else "",
                        "severity": rec.get("risk_level", "HIGH"),
                        "risk_score": rec.get("risk_score", 75),
                        "confidence": rec.get("confidence", 0.90),
                        "recommended_action": "Issue formal Change Request and fee estimate before commencing any excluded work.",
                    }
                    generated_alerts.append(alert_entry)

        # ── C8. ALERT QUALITY, PERSISTENCE, DEDUPLICATION & EMAIL COOLDOWN ──
        persisted_results = cls._persist_and_dispatch_alerts(
            db_cursor=db_cursor,
            project_id=project_id,
            document_id=document_id,
            alerts=generated_alerts,
            work_items=work_items,
            client_deps=client_deps,
            stakeholders=stakeholders or [],
            cooldown_hours=cooldown_hours,
        )

        return {
            "success": True,
            "document_date": str(document_date) if document_date else None,
            "is_provisional_plan": is_provisional,
            "alerts_count": len(generated_alerts),
            "alerts": generated_alerts,
            "persisted_results": persisted_results,
            "blocked_by_client_work_items": list(blocked_by_client_ids),
        }

    @classmethod
    def _match_mom_evidence(
        cls,
        doc_date: Optional[date],
        doc_text: str,
        activities: List[Dict[str, Any]],
        work_items: List[Dict[str, Any]],
        client_deps: List[Dict[str, Any]],
        milestones: Optional[List[Dict[str, Any]]] = None,
    ) -> None:
        """
        Extracts status, completion %, and evidence quotes from MoM for work items,
        client dependencies, and milestones.
        
        Hardened implementation:
        1. Canonical entity resolution for work items (token overlap + short title alias matching).
        2. 2-level hierarchy rollup (Parent Work Package <-> Child Items).
        3. Scoped client dependency fulfillment matching (no unscoped global wildcards).
        4. Strict milestone isolation (no global milestone 1 bleed).
        """
        STOP_WORDS = {
            "and", "or", "the", "a", "an", "in", "on", "at", "to", "for", "of", "with",
            "is", "are", "was", "were", "done", "completed", "complete", "finished",
            "started", "wip", "item", "deliverable", "work"
        }
        doc_text_l = (doc_text or "").lower()

        # ── 1. MATCH WORK ITEMS VIA CANONICAL RESOLUTION ──
        def _get_item_similarity(wi_item: Dict[str, Any], act_dict: Dict[str, Any]) -> float:
            wi_name = wi_item.get("name", "")
            act_name = (
                act_dict.get("name")
                or act_dict.get("activity")
                or act_dict.get("canonical_title")
                or act_dict.get("description")
                or ""
            )
            if not wi_name or not act_name:
                return 0.0

            # Direct ID match
            act_wi_id = act_dict.get("work_item_id") or act_dict.get("candidate_id") or act_dict.get("id")
            if act_wi_id and act_wi_id == wi_item.get("id"):
                return 1.0

            # Normalization
            w_norm = normalize_entity_name(wi_name)
            a_norm = normalize_entity_name(act_name)
            if w_norm == a_norm:
                return 1.0

            # Clean baseline name, extract short title aliases and clause parts (split by - / :)
            cleaned_w = _clean_baseline_name(wi_name)
            aliases = _extract_short_title_aliases(cleaned_w)
            clause_parts = [p.strip() for p in re.split(r'\s*[-—–:]\s*', cleaned_w) if len(p.strip()) >= 3]
            cand_strings = list(dict.fromkeys([cleaned_w, wi_name] + aliases + clause_parts))

            # Check exact or strong containment across candidate aliases
            for cand in cand_strings:
                cand_norm = normalize_entity_name(cand)
                if not cand_norm:
                    continue
                if cand_norm == a_norm:
                    return 1.0
                if len(cand_norm) >= 6 and (cand_norm in a_norm or a_norm in cand_norm):
                    return 0.95

            # Token overlap & key-content subset matching
            a_tokens = set(a_norm.split()) - STOP_WORDS
            for cand in cand_strings:
                cand_norm = normalize_entity_name(cand)
                c_tokens = set(cand_norm.split()) - STOP_WORDS
                if not c_tokens:
                    continue

                inter = c_tokens & a_tokens
                if not inter:
                    continue

                # Overlap coefficient: len(A & B) / min(len(A), len(B))
                overlap_coeff = len(inter) / min(len(c_tokens), len(a_tokens))
                if len(inter) >= 2 and overlap_coeff >= 0.75:
                    return 0.95

                # Jaccard overlap
                union = c_tokens | a_tokens
                overlap = len(inter) / len(union) if union else 0.0
                if overlap >= 0.5:
                    return overlap

                # Stem matching
                stem_c = {w.rstrip("sedign") for w in c_tokens if len(w) > 3}
                stem_a = {w.rstrip("sedign") for w in a_tokens if len(w) > 3}
                if stem_c and len(stem_c) >= 2 and (stem_c & stem_a) == stem_c:
                    return 0.90

            return 0.0

        for wi in work_items:
            matched_act = None
            best_score = 0.0

            # A. Match against extracted activities
            for act in activities:
                score = _get_item_similarity(wi, act)
                if score > best_score and score >= 0.60:
                    best_score = score
                    matched_act = act

            if matched_act:
                a_status = (matched_act.get("status") or matched_act.get("current_status") or "").upper()
                pct = matched_act.get("percent_complete") or matched_act.get("completion_percentage")
                if pct is not None:
                    try:
                        wi["percent_complete"] = float(pct)
                    except Exception:
                        pass
                else:
                    # Look for percentage in activity text (e.g. "80% done")
                    act_raw = str(matched_act.get("raw_text") or matched_act.get("activity") or matched_act.get("name") or "")
                    pct_m = re.search(r'(\d{1,3})\s*%', act_raw)
                    if pct_m:
                        wi["percent_complete"] = float(pct_m.group(1))

                if a_status in ("COMPLETED", "DONE", "RESOLVED") or wi.get("percent_complete", 0.0) >= 100.0:
                    wi["status"] = "COMPLETED"
                    wi["percent_complete"] = 100.0
                    wi["actual_end"] = str(doc_date) if doc_date else None
                elif a_status in ("IN_PROGRESS", "ACTIVE", "WIP") or wi.get("percent_complete", 0.0) > 0.0:
                    wi["status"] = "IN_PROGRESS"
                    if not wi.get("actual_start"):
                        wi["actual_start"] = str(doc_date) if doc_date else None
                wi["last_evidence_date"] = str(doc_date) if doc_date else None
            elif doc_text:
                # B. Text mention match fallback
                cleaned_name = _clean_baseline_name(wi["name"]).lower()
                aliases = [a.lower() for a in _extract_short_title_aliases(cleaned_name)]
                match_targets = [cleaned_name] + aliases

                matched_target = None
                for tgt in match_targets:
                    if len(tgt) >= 5 and tgt in doc_text:
                        matched_target = tgt
                        break

                if matched_target:
                    # Look for explicit percentage in proximity
                    pct_m = re.search(re.escape(matched_target) + r'[^.\n]*?(\d{1,3})\s*%', doc_text)
                    if not pct_m:
                        pct_m = re.search(r'(\d{1,3})\s*%[^.\n]*?' + re.escape(matched_target), doc_text)

                    if pct_m:
                        wi["percent_complete"] = float(pct_m.group(1))

                    if any(w in doc_text for w in (f"{matched_target} completed", f"{matched_target} done", f"{matched_target} delivered")):
                        wi["status"] = "COMPLETED"
                        wi["percent_complete"] = 100.0
                        wi["actual_end"] = str(doc_date) if doc_date else None
                    elif any(w in doc_text for w in (f"{matched_target} started", f"{matched_target} in progress", f"{matched_target} ongoing")) or wi.get("percent_complete", 0.0) > 0.0:
                        wi["status"] = "IN_PROGRESS"
                        if not wi.get("actual_start"):
                            wi["actual_start"] = str(doc_date) if doc_date else None
                    wi["last_evidence_date"] = str(doc_date) if doc_date else None

        # ── 2. TWO-LEVEL HIERARCHY ROLLUP (Work Package <-> Child Items) ──
        # Group items by parent package if hierarchical metadata or prefix patterns exist
        parent_map: Dict[str, Dict[str, Any]] = {}
        children_map: Dict[str, List[Dict[str, Any]]] = {}

        for wi in work_items:
            w_id = wi.get("id") or ""
            w_name = wi.get("name", "").strip()
            # If an item is explicitly tagged as a work package or has children
            if wi.get("is_work_package") or wi.get("record_category") == "WORK_PACKAGE":
                parent_map[w_id] = wi
                children_map[w_id] = []

        # Infer parents by title prefix if not explicitly tagged
        for wi in work_items:
            p_id = wi.get("parent_id") or wi.get("work_package_id")
            if p_id and p_id in parent_map:
                children_map[p_id].append(wi)
            else:
                w_name = wi.get("name", "")
                if " - " in w_name:
                    prefix = w_name.split(" - ")[0].strip()
                    # Find if a parent item exists matching prefix
                    for potential_pid, potential_p in parent_map.items():
                        if potential_p.get("name", "").strip() == prefix and potential_pid != wi.get("id"):
                            children_map[potential_pid].append(wi)
                            break

        for pid, children in children_map.items():
            parent_item = parent_map.get(pid)
            if not parent_item:
                continue

            # Case A: If parent was updated by MoM, propagate to children
            if parent_item.get("status") == "COMPLETED":
                for child in children:
                    child["status"] = "COMPLETED"
                    child["percent_complete"] = 100.0
                    child["actual_end"] = parent_item.get("actual_end")
                    child["last_evidence_date"] = parent_item.get("last_evidence_date")
            elif parent_item.get("percent_complete", 0.0) > 0.0:
                p_pct = parent_item["percent_complete"]
                for child in children:
                    if child.get("percent_complete", 0.0) < p_pct:
                        child["percent_complete"] = p_pct
                        if child.get("status") == "NOT_STARTED":
                            child["status"] = "IN_PROGRESS"
                            child["actual_start"] = parent_item.get("actual_start")

            # Case B: If child items updated, recompute parent's weighted percent_complete and status
            elif children:
                tot_effort = sum(c.get("effort_dev_weeks", 1.0) for c in children)
                done_effort = sum(c.get("effort_dev_weeks", 1.0) * (c.get("percent_complete", 0.0) / 100.0) for c in children)
                weighted_pct = round((done_effort / max(0.1, tot_effort)) * 100.0, 1)
                parent_item["percent_complete"] = weighted_pct

                if all(c.get("status") == "COMPLETED" or c.get("percent_complete", 0.0) >= 100.0 for c in children):
                    parent_item["status"] = "COMPLETED"
                    parent_item["percent_complete"] = 100.0
                    parent_item["actual_end"] = str(doc_date) if doc_date else None
                elif weighted_pct > 0.0:
                    parent_item["status"] = "IN_PROGRESS"
                    if not parent_item.get("actual_start"):
                        parent_item["actual_start"] = str(doc_date) if doc_date else None
                parent_item["last_evidence_date"] = str(doc_date) if doc_date else None

        # ── 3. MATCH CLIENT DEPENDENCIES (SCOPED, NO GLOBAL WILDCARD BUG) ──
        FULFILLMENT_VERBS = {
            "received", "provided", "granted", "provisioned", "signed off",
            "completed", "delivered", "configured", "ready", "approved", "fulfilled"
        }
        DEP_STOP_WORDS = {
            "and", "or", "the", "a", "an", "for", "to", "in", "of", "with",
            "is", "are", "dependency", "prerequisite", "client", "customer",
            "access", "environment", "infrastructure"
        }

        # Split document into distinct sentences/statements to prevent cross-statement bleed
        doc_sentences = [s.strip().lower() for s in re.split(r'[\.\n;]+', doc_text) if s.strip()]

        for dep in client_deps:
            d_name = dep.get("name", "").strip()
            d_name_lower = d_name.lower()
            if not d_name_lower:
                continue

            # Identify key distinctive tokens for this dependency
            d_tokens = set(normalize_entity_name(d_name_lower).split()) - DEP_STOP_WORDS
            if not d_tokens:
                d_tokens = set(normalize_entity_name(d_name_lower).split())

            is_fulfilled = False
            evidence_str = ""

            # Check against extracted activities first
            for act in activities:
                a_name = (act.get("name") or act.get("activity") or act.get("description") or "").lower()
                a_status = (act.get("status") or act.get("current_status") or "").upper()
                if a_name and (d_name_lower in a_name or (d_tokens and d_tokens.issubset(set(a_name.split())))):
                    if a_status in ("COMPLETED", "DONE", "RECEIVED", "FULFILLED") or any(v in a_name for v in FULFILLMENT_VERBS):
                        is_fulfilled = True
                        evidence_str = f"MoM activity '{a_name}' marked {a_status or 'fulfilled'}"
                        break

            # Check scoped sentences in doc_text
            if not is_fulfilled:
                for sentence in doc_sentences:
                    has_fulfillment_verb = any(v in sentence for v in FULFILLMENT_VERBS)
                    if not has_fulfillment_verb:
                        continue

                    # Distinctive token containment check
                    s_tokens = set(normalize_entity_name(sentence).split())
                    matched_tokens = d_tokens & s_tokens
                    if d_name_lower in sentence:
                        is_fulfilled = True
                        evidence_str = f"MoM text evidence: '{sentence}'"
                        break
                    elif d_tokens and len(matched_tokens) >= min(2, len(d_tokens)):
                        is_fulfilled = True
                        evidence_str = f"MoM text evidence: '{sentence}'"
                        break

            if is_fulfilled:
                dep["status"] = "RECEIVED"
                dep["received_date"] = str(doc_date) if doc_date else None
                dep["evidence"] = evidence_str or f"MoM evidence on {doc_date}: prerequisite fulfilled"

        # ── 4. MATCH MILESTONES (STRICT ISOLATION, NO MILESTONE 1 BLEED) ──
        for ms in (milestones or []):
            m_name = (ms.get("name") or "").lower()
            m_id = (ms.get("id") or "").lower()
            ms_completed = False

            # Direct name match with completion verbs
            if m_name:
                completion_patterns = [
                    f"{m_name} completed",
                    f"{m_name} has successfully completed",
                    f"{m_name} is complete",
                    f"{m_name} signed off",
                    f"{m_name} achieved",
                    f"completed {m_name}",
                    f"signed off on {m_name}",
                ]
                if any(p in doc_text_l for p in completion_patterns):
                    ms_completed = True

            # Direct ID match
            if not ms_completed and m_id:
                if f"{m_id} completed" in doc_text_l or f"{m_id} achieved" in doc_text_l:
                    ms_completed = True

            # Strictly scoped milestone-number match: "milestone N completed" only matches milestone N
            if not ms_completed:
                ms_matches = re.findall(
                    r'milestone\s*(\d+)\s*(?:has\s+successfully\s+completed|completed|achieved|is\s+complete|signed\s+off)',
                    doc_text_l
                )
                for num_str in ms_matches:
                    is_this_ms = (
                        m_id in (f"ms_{num_str}", f"m{num_str}", f"milestone_{num_str}", f"milestone{num_str}", num_str)
                        or f"milestone {num_str}" in m_name
                        or f"milestone{num_str}" in m_name
                    )
                    if is_this_ms:
                        ms_completed = True
                        break

            if ms_completed:
                ms["status"] = "COMPLETED"

    @classmethod
    def _is_email_on_cooldown(
        cls,
        db_cursor,
        project_id: int,
        subject: str,
        cooldown_hours: int = 24,
    ) -> bool:
        """
        Durable cooldown check.
        Checks database `alerts` table and `tracker_items` via AlertService,
        falling back to in-memory cache when database is unavailable.
        """
        from services.alert_service import AlertService
        conn = getattr(db_cursor, "connection", None)
        if AlertService.is_email_on_cooldown(project_id=project_id, subject=subject, cooldown_hours=cooldown_hours, conn=conn):
            return True

        now = datetime.now(timezone.utc)
        sub_key = subject.strip().lower()

        # 1. Check database tracker_items if cursor available
        if db_cursor:
            try:
                db_cursor.execute("""
                    SELECT MAX(created_at) as last_created
                    FROM tracker_items
                    WHERE project_id = %s
                      AND LOWER(title) = %s
                      AND risk_level IN ('HIGH', 'CRITICAL')
                """, (project_id, sub_key))
                row = db_cursor.fetchone()
                if row and row.get("last_created"):
                    last_dt = row["last_created"]
                    if hasattr(last_dt, "tzinfo") and last_dt.tzinfo is None:
                        last_dt = last_dt.replace(tzinfo=timezone.utc)
                    elapsed = (now - last_dt).total_seconds() / 3600.0
                    if elapsed < cooldown_hours:
                        return True
            except Exception:
                pass

        # 2. Check in-memory cache
        cache_key = (project_id, sub_key)
        last_sent = cls._EMAIL_COOLDOWN_CACHE.get(cache_key)
        if last_sent:
            if hasattr(last_sent, "tzinfo") and last_sent.tzinfo is None:
                last_sent = last_sent.replace(tzinfo=timezone.utc)
            elapsed = (now - last_sent).total_seconds() / 3600.0
            if elapsed < cooldown_hours:
                return True

        return False

    @classmethod
    def evaluate_stale_projects(
        cls,
        db_cursor,
        server_date: Optional[date] = None,
        stale_cadence_days: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        """
        Scheduled sweep method to evaluate all active projects for stale progress updates ("silence").
        Raises STALE_DATA alert when elapsed time since the latest MoM / progress update exceeds stale_cadence_days.
        """
        today = server_date or date.today()
        cadence = stale_cadence_days or cls.DEFAULT_STALE_CADENCE_DAYS
        stale_alerts: List[Dict[str, Any]] = []

        if not db_cursor:
            return stale_alerts

        try:
            # Query active projects
            db_cursor.execute("""
                SELECT id, name, created_at
                FROM projects
                WHERE status = 'ACTIVE' OR status IS NULL
            """)
            projects = db_cursor.fetchall()
            for proj in projects:
                p_id = proj["id"]
                p_name = proj.get("name") or f"Project {p_id}"

                # Find latest MoM date or document processed
                db_cursor.execute("""
                    SELECT MAX(COALESCE(created_at, updated_at)) as latest_doc_dt
                    FROM documents
                    WHERE project_id = %s
                """, (p_id,))
                doc_row = db_cursor.fetchone()
                latest_dt = doc_row.get("latest_doc_dt") if doc_row else None

                # Fallback to project creation date
                if not latest_dt:
                    latest_dt = proj.get("created_at")

                if latest_dt:
                    if isinstance(latest_dt, datetime):
                        last_active_date = latest_dt.date()
                    else:
                        try:
                            last_active_date = datetime.strptime(str(latest_dt)[:10], "%Y-%m-%d").date()
                        except Exception:
                            last_active_date = today
                else:
                    last_active_date = today

                elapsed_days = (today - last_active_date).days
                if elapsed_days > cadence:
                    # Check if an OPEN STALE_DATA tracker item already exists to prevent duplicate open tickets
                    db_cursor.execute("""
                        SELECT id FROM tracker_items
                        WHERE project_id = %s
                          AND risk_category = 'STALE_DATA'
                          AND status = 'OPEN'
                    """, (p_id,))
                    existing = db_cursor.fetchone()
                    if existing:
                        continue

                    alert_entry = {
                        "alert_type": "STALE_DATA",
                        "subject": f"Stale Project Data: No Recent MoM Upload ({p_name})",
                        "title": f"Stale Project Data: No Recent MoM Upload ({p_name})",
                        "what": f"Scheduled sweep as of {today}: No MoM or progress update processed for {elapsed_days} calendar days (exceeds {cadence}-day cadence). Delivery forecasts may be out of date.",
                        "why": f"Active delivery tracking requires regular status reporting. Project has been silent since {last_active_date}.",
                        "evidence_quote": f"Scheduled silence sweep: last activity recorded on {last_active_date}.",
                        "evidence_date": str(today),
                        "owner": "PMO / Engagement Manager",
                        "problem_date": str(today),
                        "severity": "MEDIUM",
                        "risk_score": 45,
                        "confidence": 1.0,
                        "project_id": p_id,
                        "recommended_action": "Request updated Meeting Minutes or Weekly Status Report from the engagement team.",
                    }

                    # Persist to tracker
                    try:
                        from agents.tracker_audit_agent import TrackerAuditAgent
                        TrackerAuditAgent.persist_tracker_item(
                            db_cursor=db_cursor,
                            project_id=p_id,
                            document_id=0,
                            item_type="ACTIVITY",
                            is_out_of_scope=False,
                            risk_score=45,
                            risk_level="MEDIUM",
                            risk_category="STALE_DATA",
                            confidence=1.0,
                            reasoning=json.dumps(alert_entry),
                            requires_escalation=False,
                            title=alert_entry["title"],
                            status="OPEN",
                            risk_source="LEADING_INDICATOR",
                            recommended_action=alert_entry["recommended_action"],
                            execution_status="IN_PROGRESS",
                            risk_status="OPEN",
                            owner="PMO / Engagement Manager",
                        )
                    except Exception:
                        pass

                    stale_alerts.append(alert_entry)
        except Exception:
            pass

        return stale_alerts

    @classmethod
    def _persist_and_dispatch_alerts(
        cls,
        db_cursor,
        project_id: int,
        document_id: int,
        alerts: List[Dict[str, Any]],
        work_items: List[Dict[str, Any]],
        client_deps: List[Dict[str, Any]],
        stakeholders: List[Dict[str, Any]],
        cooldown_hours: int = 24,
    ) -> List[Dict[str, Any]]:
        """
        Deduplicates by (type, subject), updates tracker_items, auto-resolves cleared conditions,
        and emails HIGH / CRITICAL alerts subject to durable DB cooldown.
        """
        from agents.tracker_audit_agent import TrackerAuditAgent
        from agents.alerting_agent import AlertingAgent

        persisted = []
        now = datetime.now(timezone.utc)

        # Auto-resolve checks: resolve any open tracker item for work items that are now COMPLETED
        for wi in work_items:
            if wi.get("status") == "COMPLETED" or wi.get("percent_complete", 0.0) >= 100.0:
                try:
                    if db_cursor:
                        TrackerAuditAgent.persist_tracker_item(
                            db_cursor=db_cursor,
                            project_id=project_id,
                            document_id=document_id,
                            item_type="ACTIVITY",
                            is_out_of_scope=False,
                            risk_score=0,
                            risk_level="LOW",
                            risk_category="RESOLVED",
                            confidence=1.0,
                            reasoning=json.dumps({"update_note": "Auto-resolved on completion", "percent_complete": 100.0}),
                            requires_escalation=False,
                            title=f"Work Item at Risk: {wi['name']}",
                            status="RESOLVED",
                            resolve_only=True,
                            execution_status="COMPLETED",
                            risk_status="RESOLVED",
                        )
                except Exception:
                    pass

        # Also auto-resolve dependencies marked RECEIVED
        for dep in client_deps:
            if dep.get("status") == "RECEIVED":
                try:
                    if db_cursor:
                        TrackerAuditAgent.persist_tracker_item(
                            db_cursor=db_cursor,
                            project_id=project_id,
                            document_id=document_id,
                            item_type="BLOCKER",
                            is_out_of_scope=False,
                            risk_score=0,
                            risk_level="LOW",
                            risk_category="RESOLVED",
                            confidence=1.0,
                            reasoning=json.dumps({"update_note": "Auto-resolved upon client fulfillment", "status": "RECEIVED"}),
                            requires_escalation=False,
                            title=f"Client Dependency: {dep['name']}",
                            status="RESOLVED",
                            resolve_only=True,
                            execution_status="COMPLETED",
                            risk_status="RESOLVED",
                        )
                except Exception:
                    pass

        # Persist and dispatch active alerts
        for alt in alerts:
            subject = alt.get("subject", "Project Alert")
            sev = alt.get("severity", "MEDIUM")
            score = alt.get("risk_score", 60)
            owner = alt.get("owner", "VENDOR")
            problem_date = alt.get("problem_date")
            rec_action = alt.get("recommended_action")

            reasoning_dict = {
                "what": alt.get("what"),
                "why": alt.get("why"),
                "owner": owner,
                "problem_date": problem_date,
                "evidence_quote": alt.get("evidence_quote"),
                "evidence_date": alt.get("evidence_date"),
                "recommended_action": rec_action,
                "is_estimated": alt.get("is_estimated", False),
            }
            reasoning_json = json.dumps(reasoning_dict)

            # Persist to tracker
            tracker_id = None
            try:
                if db_cursor:
                    tracker_id = TrackerAuditAgent.persist_tracker_item(
                        db_cursor=db_cursor,
                        project_id=project_id,
                        document_id=document_id,
                        item_type="BLOCKER" if owner == "CLIENT" else "ACTIVITY",
                        is_out_of_scope=(alt.get("alert_type") == "SCOPE_CREEP"),
                        risk_score=score,
                        risk_level=sev,
                        risk_category=alt.get("alert_type"),
                        confidence=alt.get("confidence", 0.85),
                        reasoning=reasoning_json,
                        requires_escalation=(sev in ("HIGH", "CRITICAL")),
                        title=alt.get("title", subject),
                        status="OPEN",
                        risk_source="LEADING_INDICATOR",
                        recommended_action=rec_action,
                        execution_status="IN_PROGRESS" if owner == "VENDOR" else "BLOCKED",
                        risk_status="OPEN",
                        owner=owner,
                    )
            except Exception:
                pass

            alt["tracker_id"] = tracker_id
            persisted.append(alt)

            # Email dispatch via AlertingAgent for HIGH / CRITICAL alerts with durable cooldown
            if sev in ("HIGH", "CRITICAL"):
                is_on_cooldown = cls._is_email_on_cooldown(
                    db_cursor=db_cursor,
                    project_id=project_id,
                    subject=subject,
                    cooldown_hours=cooldown_hours,
                )

                if not is_on_cooldown:
                    try:
                        from services.alert_service import AlertService
                        cls._EMAIL_COOLDOWN_CACHE[(project_id, subject.strip().lower())] = now
                        AlertService.record_alert(
                            project_id=project_id,
                            subject=subject,
                            recipient="stakeholders",
                            content=alt.get("what", ""),
                            conn=getattr(db_cursor, "connection", None)
                        )
                        AlertingAgent.dispatch_alert(
                            project_id=project_id,
                            item_name=subject,
                            reasoning=f"{alt.get('what')}\n\nWhy: {alt.get('why')}\nRecommended Action: {rec_action}",
                            stakeholders=stakeholders,
                            db_cursor=db_cursor,
                        )
                        alt["email_dispatched"] = True
                    except Exception:
                        alt["email_dispatched"] = False
                else:
                    alt["email_cooldown_skipped"] = True

        return persisted
