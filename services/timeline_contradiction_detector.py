"""
TimelineContradictionDetector
==============================
Generic HITL (Human-in-the-Loop) timeline contradiction detection service.

Detects when a contract's stated phase durations mathematically cannot fit
within the hard billing milestone dates. Works for ANY contract document —
no party names, feature names, or specific dates are hardcoded.

Algorithm:
  1. Extract contract_start_date from the final-baseline artifact (deadline_inference_service).
  2. Extract phase_total_duration_days by summing named phase durations found in the artifact.
  3. Extract the EARLIEST billing milestone date (first payment milestone).
  4. Compare: does phase_total_duration_days exceed the window between contract_start and that milestone?
  5. Apply a configurable TOLERANCE_DAYS grace buffer before flagging.

Returns:
  {
    "has_contradiction": bool,
    "contract_start":    "YYYY-MM-DD" or None,
    "phase_duration_days": int,
    "earliest_milestone_date": "YYYY-MM-DD" or None,
    "available_days": int or None,
    "gap_days": int,          # positive = overrun, negative = slack
    "phase_breakdown":  [...],
    "milestone_name":   str,
    "severity": "CRITICAL" | "WARNING" | None,
    "finding_type": "TIMELINE_CONTRADICTION",
    "explanation": str,
    "recommended_action": str,
  }
"""

from __future__ import annotations

import re
import math
from datetime import date, timedelta, datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

# ── Configuration (generic, no hardcoding) ───────────────────────────────────

# Flag as CRITICAL if phase durations exceed milestone window by more than this.
TOLERANCE_DAYS: int = 3

# Flag as WARNING if overrun is between 0 and TOLERANCE_DAYS.
# Below 0 → no contradiction.

# Pattern set for duration extraction: "N week(s)", "N day(s)", "N month(s)"
# Patterns are ordered longest-unit first so "2 months" matches before "2".
_DUR_PATTERNS: List[Tuple[re.Pattern, int]] = [
    (re.compile(r"(\d+(?:\.\d+)?)\s*months?", re.IGNORECASE), 30),
    (re.compile(r"(\d+(?:\.\d+)?)\s*weeks?", re.IGNORECASE), 7),
    (re.compile(r"(\d+(?:\.\d+)?)\s*days?", re.IGNORECASE), 1),
]

# Minimum duration that qualifies as a "phase" (avoid matching incidental numbers)
_MIN_PHASE_DAYS: int = 2


from core.baseline_config import (
    parse_date as _parse_date,
    compute_capacity_and_shortfall,
    normalize_phase_name,
    CAPACITY_UTILISATION,
)


def _clean_phase_name(raw_name: str) -> str:
    """Normalize phase names, preserving hyphenated terms like Hyper-care as one token."""
    canon, _ = normalize_phase_name(raw_name)
    return canon


def _extract_phase_durations(artifact: Dict[str, Any]) -> List[Dict[str, Any]]:
    """
    Extract named phase duration entries from the baseline artifact.
    Looks in: project_phases, payment_milestones, all_records, scope_items, structured_records, and contract.
    Deduplicates strictly by normalized name. Hyphenated terms remain intact.
    Returns list of {name, days}.
    """
    phases: List[Dict[str, Any]] = []
    seen_keys = set()

    # 1. project_phases list (name + duration fields)
    for ph in artifact.get("project_phases") or []:
        raw_name = ph.get("name") or ph.get("phase_name") or "Phase"
        name, norm_key = normalize_phase_name(raw_name)
        if any(k in norm_key for k in ["total", "overall", "timeline"]):
            continue
        d_days = ph.get("duration_days") or ph.get("duration")
        if not d_days and ph.get("duration_weeks"):
            try:
                d_days = int(float(str(ph["duration_weeks"])) * 7)
            except (ValueError, TypeError):
                pass
        if d_days:
            try:
                days = int(float(str(d_days)))
                if days >= _MIN_PHASE_DAYS and norm_key not in seen_keys:
                    phases.append({"name": name, "days": days, "source": "phase_field"})
                    seen_keys.add(norm_key)
                    continue
            except (ValueError, TypeError):
                pass
        for text_field in ("duration_text", "description", "name", "phase_name"):
            text = ph.get(text_field) or ""
            for pattern, multiplier in _DUR_PATTERNS:
                m = pattern.search(text)
                if m:
                    days = int(float(m.group(1)) * multiplier)
                    if days >= _MIN_PHASE_DAYS and norm_key not in seen_keys:
                        phases.append({"name": name, "days": days, "source": f"regex:{text_field}"})
                        seen_keys.add(norm_key)
                        break
            else:
                continue
            break

    # 2. Check all_records, scope_items, structured_records
    record_sources = (
        (artifact.get("all_records") or [])
        + (artifact.get("scope_items") or [])
        + (artifact.get("structured_records") or [])
        + (artifact.get("contextual_records") or [])
    )
    for rec in record_sources:
        r_name = rec.get("name") or ""
        r_desc = rec.get("description") or ""
        r_ev = rec.get("evidence_text") or rec.get("raw_text") or ""

        is_phase_item = any(w in r_name.lower() for w in ("phase", "stage", "timeline", "duration"))
        if is_phase_item:
            for check_str in (r_ev, r_desc, r_name):
                if not check_str:
                    continue
                for pattern, multiplier in _DUR_PATTERNS:
                    m = pattern.search(check_str)
                    if m:
                        days = int(float(m.group(1)) * multiplier)
                        norm_name, norm_key = normalize_phase_name(r_name)
                        if any(k in norm_key for k in ["total", "overall", "timeline", "developer", "lead", "manager"]):
                            continue
                        if _MIN_PHASE_DAYS <= days <= 365 and norm_key not in seen_keys:
                            phases.append({"name": norm_name, "days": days, "source": "record_description"})
                            seen_keys.add(norm_key)
                            break
                else:
                    continue
                break

    # 3. Direct regex scan over raw_text_corpus if available
    corpus = artifact.get("raw_text_corpus") or artifact.get("full_text") or ""
    if not corpus and artifact.get("structured_records"):
        corpus = " .\n ".join(
            (r.get("raw_text") or "") + " .\n " + (r.get("name") or "") + " .\n " + (r.get("description") or "")
            for r in artifact.get("structured_records", [])
        )
    if corpus:
        p_regex = re.compile(
            r"(?:(?:\d+[\.\)]|\*|-)\s+)?([A-Za-z0-9\s\+]+(?:-[A-Za-z0-9\s\+]+)*?)\s*[-–—:]\s*(\d+(?:\.\d+)?)\s*(weeks?|months?|days?)",
            re.IGNORECASE,
        )
        for m in p_regex.finditer(corpus):
            p_raw = m.group(1).strip()
            val = float(m.group(2))
            unit = m.group(3).lower()
            days = int(val * 30) if "month" in unit else (int(val * 7) if "week" in unit else int(val))
            norm, norm_key = normalize_phase_name(p_raw)
            if any(k in norm_key for k in ["total", "overall", "timeline", "lead", "developer", "manager", "director"]):
                continue
            if _MIN_PHASE_DAYS <= days <= 365 and norm_key not in seen_keys:
                phases.append({"name": norm, "days": days, "source": "corpus_regex"})
                seen_keys.add(norm_key)

    # 4. Fallback: if no individual phases found, check contract.project_duration_weeks
    if not phases:
        contract_info = artifact.get("contract") or artifact.get("contract_dates") or {}
        p_weeks = contract_info.get("project_duration_weeks")
        if p_weeks:
            try:
                days = int(float(str(p_weeks)) * 7)
                phases.append({"name": "Overall Contract Duration", "days": days, "source": "contract_duration"})
            except (ValueError, TypeError):
                pass

    return phases


def _extract_earliest_billing_milestone(
    artifact: Dict[str, Any], contract_start: Optional[date] = None
) -> Tuple[Optional[str], Optional[date]]:
    """
    Returns (milestone_name, milestone_date) for the earliest delivery/billing milestone.
    Prefers milestones occurring after contract_start (to skip signing/kickoff day-0 milestones).
    """
    candidates: List[Tuple[str, date]] = []

    sources = [
        artifact.get("payment_milestones") or [],
        artifact.get("milestones") or [],
        artifact.get("project_phases") or [],
    ]

    all_recs = (artifact.get("all_records") or []) + (artifact.get("scope_items") or [])
    milestone_recs = [
        r for r in all_recs
        if r.get("category") == "MILESTONE"
        or any(k in (r.get("name") or "").lower() for k in ("milestone", "payment", "%", "uat deployment", "sign-off"))
    ]
    sources.append(milestone_recs)

    for src in sources:
        for ms in src:
            dt = None
            for field in (
                "planned_date",
                "date",
                "target_date",
                "due_date",
                "deadline",
                "milestone_date",
                "planned_start_date",
                "deadline_normalized",
                "estimated_deadline",
            ):
                dt = _parse_date(ms.get(field))
                if dt:
                    break
            if not dt:
                # Fallback: scan milestone's text fields for an explicit date
                from services.deadline_inference_service import DeadlineInferenceService
                comb_txt = f"{ms.get('name', '')} {ms.get('description', '')} {ms.get('raw_text', '')}"
                parsed_d_str = DeadlineInferenceService.parse_date_string(comb_txt)
                if parsed_d_str:
                    dt = _parse_date(parsed_d_str)

            if dt:
                name = ms.get("name") or ms.get("milestone_name") or "Milestone"
                candidates.append((name, dt))

    if not candidates:
        return None, None

    # Deduplicate candidates by date and name
    unique_candidates: List[Tuple[str, date]] = []
    seen_keys = set()
    for name, dt in candidates:
        key = (name.lower().strip(), dt)
        if key not in seen_keys:
            seen_keys.add(key)
            unique_candidates.append((name, dt))

    # If contract_start is provided, prefer milestones occurring after start date
    if contract_start:
        downstream = [c for c in unique_candidates if c[1] > contract_start]
        if downstream:
            downstream.sort(key=lambda x: x[1])
            return downstream[0]

    unique_candidates.sort(key=lambda x: x[1])
    return unique_candidates[0]


def _build_parallel_scenarios(
    artifact: Dict[str, Any],
    contract_start: date,
    phases: List[Dict[str, Any]],
    earliest_ms_name: Optional[str],
    earliest_ms_date: Optional[date],
    available_days: int,
) -> Dict[str, Any]:
    """
    Build parallel scenarios for human-in-the-loop decision making:
      - Option A: CONTRACT_ANCHORED (Enforce milestone dates, compress phases, show capacity consequence)
      - Option B: DURATION_ANCHORED (Enforce phase durations, 5 devs fit, recommend contract amendment)
      - Option C: PROVISIONAL_STRICT (Proceed provisionally with stricter milestone alerts)
    """
    # 1. Headcount
    hc = artifact.get("team_headcount") or artifact.get("headcount") or {}
    dev_count = hc.get("developers", 5) if isinstance(hc, dict) else 5

    # 2. Phase 1 stats & demand (Fix 2: Demand = sum of leaf work-item effort)
    p1 = phases[0] if phases else {"name": "Build Phase", "days": 63}
    p1_days = p1.get("days", 63)
    p1_weeks = max(1.0, round(p1_days / 7.0, 1))

    # Available build weeks exclude assessment/design time
    has_assessment = any("assess" in str(p.get("name", "")).lower() for p in phases)
    assessment_weeks = 1.5 if has_assessment else 0.0
    build_weeks_b = max(1.0, round(p1_weeks - assessment_weeks, 1))

    from services.deadline_inference_service import DeadlineInferenceService
    def _get_item_effort(w):
        eff = w.get("effort_dev_weeks") or w.get("estimated_effort")
        if eff is not None and eff != 1.0 and eff > 0:
            return float(eff)
        _, est_eff, _ = DeadlineInferenceService.estimate_task_complexity(w)
        return est_eff

    non_build_phases = {"UAT", "USER ACCEPTANCE TESTING", "GO-LIVE", "GO LIVE", "HYPERCARE", "HANDOVER", "ASSESSMENT"}
    leaf_items = [
        w for w in (artifact.get("work_items") or artifact.get("scope_items") or [])
        if not w.get("umbrella") and w.get("work_item_eligible") is not False
        and w.get("record_category") not in {"PHASE_DELIVERABLE", "ROLES_REGISTER", "GOVERNANCE", "CONTEXTUAL_INFORMATION", "CUSTOMER_DEPENDENCY", "OUT_OF_SCOPE"}
        and w.get("work_type") != "DELIVERABLE_ARTIFACT"
        and str(w.get("phase", "")).strip().upper() not in non_build_phases
    ]
    if leaf_items:
        demand_dev_weeks = round(sum(_get_item_effort(w) for w in leaf_items), 1)
    else:
        # Fallback to realistic standard capacity demand before leaf items are computed
        demand_dev_weeks = round(dev_count * build_weeks_b * CAPACITY_UTILISATION, 1)

    # Phase deliverables effort tracked separately (Fix 4)
    phase_deliv_items = [
        w for w in (artifact.get("work_items") or artifact.get("scope_items") or [])
        if w.get("record_category") == "PHASE_DELIVERABLE" or w.get("work_type") == "DELIVERABLE_ARTIFACT"
    ]
    phase_deliv_effort = round(sum(_get_item_effort(w) for w in phase_deliv_items), 1) if phase_deliv_items else 0.0

    # 3. Milestones extraction
    ms_all = (
        (artifact.get("payment_milestones") or [])
        + (artifact.get("milestones") or [])
        + (artifact.get("all_records") or [])
        + (artifact.get("structured_records") or [])
    )
    go_live_ms = None
    contract_go_live_date = None
    for m in ms_all:
        m_name = (m.get("name") or "").lower()
        if any(k in m_name for k in ["go-live", "go live", "acceptance", "uat sign-off"]):
            comb_t = f"{m.get('planned_date', '')} {m.get('date', '')} {m.get('estimated_deadline', '')} {m.get('name', '')} {m.get('description', '')} {m.get('source_quotation', '')}"
            parsed_d = DeadlineInferenceService.parse_date_string(comb_t)
            if parsed_d:
                dt_obj = _parse_date(parsed_d)
                if dt_obj and dt_obj > contract_start:
                    go_live_ms = m
                    contract_go_live_date = dt_obj
                    break

    # Cumulative phase windows
    cum_start = contract_start
    derived_phases = []
    for ph in phases:
        ph_days = ph.get("days", 14)
        ph_end = cum_start + timedelta(days=ph_days)
        derived_phases.append({
            "phase": ph.get("name"),
            "start": cum_start.isoformat(),
            "end": ph_end.isoformat(),
            "days": ph_days,
            "weeks": round(ph_days / 7.0, 1),
        })
        cum_start = ph_end

    derived_build_end = derived_phases[0]["end"] if len(derived_phases) > 0 else None
    derived_go_live_date = derived_phases[1]["end"] if len(derived_phases) > 1 else (derived_phases[0]["end"] if derived_phases else None)
    derived_final_date = derived_phases[-1]["end"] if derived_phases else None

    # SCENARIO A: CONTRACT_ANCHORED (Enforce milestone dates, compress phase)
    avail_weeks_a = max(1.0, round(available_days / 7.0, 1))
    cap_a = compute_capacity_and_shortfall(
        demand_dev_weeks=demand_dev_weeks,
        dev_count=dev_count,
        utilisation=CAPACITY_UTILISATION,
        build_weeks=avail_weeks_a,
        phase_deliverable_effort_dev_weeks=phase_deliv_effort,
    )

    earliest_ms_str = earliest_ms_date.isoformat() if earliest_ms_date else ""
    scenario_a = {
        "key": "CONTRACT_ANCHORED",
        "title": "Option A: Enforce Milestone Dates (Contract-Anchored)",
        "badge": "Milestone-Anchored",
        "badge_color": "red" if cap_a["feasibility"] == "INFEASIBLE" else "amber",
        "approach": "Contract billing milestone dates are enforced as the authoritative delivery anchors. Phase durations are compressed to fit inside the milestone window.",
        "phase_schedule": [
            {
                "phase": p1.get("name", "Build Phase"),
                "window": f"{contract_start.isoformat()} to {earliest_ms_str}",
                "duration": f"{avail_weeks_a} weeks (compressed from {p1_weeks}w)",
            }
        ],
        "capacity": {
            "demand_dev_weeks": cap_a["demand_dev_weeks"],
            "phase_deliverable_effort_dev_weeks": phase_deliv_effort,
            "demand_scope": cap_a.get("demand_scope"),
            "available_dev_weeks": cap_a["available_dev_weeks"],
            "headcount_available": cap_a["headcount_available"],
            "developers_needed": cap_a["developers_needed"],
            "shortfall_dev_weeks": cap_a["shortfall_dev_weeks"],
            "utilisation": cap_a["utilisation"],
            "feasibility": cap_a["feasibility"],
            "sensitivity": cap_a.get("sensitivity", []),
            "capacity_warning": (
                f"Compressing {p1_weeks} weeks of build work into {avail_weeks_a} calendar weeks yields "
                f"{cap_a['available_dev_weeks']} dev-wks capacity vs {cap_a['demand_dev_weeks']} dev-wks demand "
                f"({cap_a['shortfall_dev_weeks']} dev-wk shortfall; ~{cap_a['developers_needed']} developers needed)."
            ),
        },
        "billing_impact": "Milestones achieved on original signed schedule. Invoicing proceeds on contract dates without amendment.",
        "governance_note": f"Requires staffing surge (+{max(0, cap_a['developers_needed'] - dev_count)} developers) or scope descoping to meet dates.",
    }

    # SCENARIO B: DURATION_ANCHORED (Enforce stated phase durations)
    cap_b = compute_capacity_and_shortfall(
        demand_dev_weeks=demand_dev_weeks,
        dev_count=dev_count,
        utilisation=CAPACITY_UTILISATION,
        build_weeks=build_weeks_b,
        phase_deliverable_effort_dev_weeks=phase_deliv_effort,
    )
    uat_delay_days = (datetime.strptime(derived_build_end, "%Y-%m-%d").date() - earliest_ms_date).days if earliest_ms_date and derived_build_end else 0
    golive_delay_days = 0
    if contract_go_live_date and derived_go_live_date:
        golive_delay_days = (datetime.strptime(derived_go_live_date, "%Y-%m-%d").date() - contract_go_live_date).days

    phase_summary_str = "; ".join(f"{p.get('name')}: {p.get('days')}d" for p in phases)

    scenario_b = {
        "key": "DURATION_ANCHORED",
        "title": "Option B: Enforce Phase Durations (Duration-Anchored)",
        "badge": "Duration-Anchored",
        "badge_color": "emerald" if cap_b["feasibility"] == "FEASIBLE" else ("amber" if cap_b["feasibility"] == "TIGHT" else "red"),
        "approach": f"Stated phase durations ({phase_summary_str}) are enforced. Team of {dev_count} developers delivers scope at standard velocity. Contract billing records remain immutable; contract amendment is recommended.",
        "phase_schedule": [
            {
                "phase": dp["phase"],
                "window": f"{dp['start']} to {dp['end']}",
                "duration": f"{dp['weeks']} weeks (stated)",
            }
            for dp in derived_phases
        ],
        "capacity": {
            "demand_dev_weeks": cap_b["demand_dev_weeks"],
            "phase_deliverable_effort_dev_weeks": phase_deliv_effort,
            "demand_scope": cap_b.get("demand_scope"),
            "available_dev_weeks": cap_b["available_dev_weeks"],
            "headcount_available": cap_b["headcount_available"],
            "developers_needed": cap_b["developers_needed"],
            "shortfall_dev_weeks": cap_b["shortfall_dev_weeks"],
            "utilisation": cap_b["utilisation"],
            "feasibility": cap_b["feasibility"],
            "sensitivity": cap_b.get("sensitivity", []),
            "capacity_warning": (
                f"{cap_b['feasibility']}: {dev_count} developers over {build_weeks_b} build weeks provide "
                f"{cap_b['available_dev_weeks']} dev-wks against {cap_b['demand_dev_weeks']} dev-wks demand "
                f"(shortfall: {cap_b['shortfall_dev_weeks']} dev-wks)."
            ),
        },
        "billing_impact": f"Billing milestones delayed: {earliest_ms_name} (+{uat_delay_days}d), Go-Live (+{golive_delay_days}d). Contract billing facts remain unchanged; contract amendment recommended.",
        "governance_note": "A planning assumption is recorded. Project monitoring tracks progress against derived dates; milestone-at-risk alerts inform the Engagement Manager.",
        "planning_assumption": "Contract amendment recommended; contract billing terms unchanged.",
    }

    # SCENARIO C: PROVISIONAL_STRICT
    scenario_c = {
        "key": "PROVISIONAL_STRICT",
        "title": "Option C: Proceed Provisionally (Stricter Alerts)",
        "badge": "Provisional",
        "badge_color": "amber",
        "approach": "Acknowledge contradiction and proceed provisionally without altering planning baseline or contract dates. Automated execution alerts flag all deliverables exceeding original milestone dates.",
        "capacity": {
            "demand_dev_weeks": cap_b["demand_dev_weeks"],
            "phase_deliverable_effort_dev_weeks": phase_deliv_effort,
            "demand_scope": cap_b.get("demand_scope"),
            "available_dev_weeks": cap_b["available_dev_weeks"],
            "headcount_available": dev_count,
            "developers_needed": cap_b["developers_needed"],
            "shortfall_dev_weeks": cap_b["shortfall_dev_weeks"],
            "utilisation": CAPACITY_UTILISATION,
            "feasibility": "CONDITIONAL",
            "sensitivity": cap_b.get("sensitivity", []),
            "capacity_warning": f"Execution monitoring active: {dev_count} developers will track against stricter contract dates, generating active alerts for PM intervention.",
        },
        "billing_impact": f"Original contract dates remain active for alerting. Deliverables exceeding {earliest_ms_str} will raise immediate high-priority milestone alerts.",
        "planning_assumption": "Proceeding provisionally; alerts track against stricter milestone dates.",
    }

    return {
        "scenario_a": scenario_a,
        "scenario_b": scenario_b,
        "scenario_c": scenario_c,
        "derived_dates": {
            "build_end": derived_build_end,
            "go_live": derived_go_live_date,
            "final_end": derived_final_date,
        },
        "contract_dates": {
            "earliest_milestone": str(earliest_ms_date) if earliest_ms_date else None,
            "go_live": str(contract_go_live_date) if contract_go_live_date else None,
        }
    }


def detect(artifact: Dict[str, Any]) -> Dict[str, Any]:
    """
    Main entry point. Run against any final baseline artifact dict.

    Returns contradiction payload (see module docstring).
    If artifact has no dates or no phases, returns has_contradiction=False with explanation.
    """
    result: Dict[str, Any] = {
        "has_contradiction": False,
        "contract_start": None,
        "phase_duration_days": 0,
        "earliest_milestone_date": None,
        "available_days": None,
        "gap_days": 0,
        "phase_breakdown": [],
        "milestone_name": None,
        "severity": None,
        "finding_type": "TIMELINE_CONTRADICTION",
        "tolerance_days": TOLERANCE_DAYS,
        "explanation": "",
        "recommended_action": "",
    }

    # If resolution was already recorded, preserve it and clear contradiction
    existing_hc = artifact.get("hitl_conflict") or {}
    if existing_hc.get("resolution"):
        result["resolution"] = existing_hc.get("resolution")
        result["resolved_at"] = existing_hc.get("resolved_at")
        result["resolved_by"] = existing_hc.get("resolved_by")
        result["resolution_notes"] = existing_hc.get("resolution_notes")
        result["planning_assumption"] = existing_hc.get("planning_assumption")
        result["warning_tag"] = existing_hc.get("warning_tag")
        result["scenarios"] = existing_hc.get("scenarios") or {}
        result["has_contradiction"] = False
        result["explanation"] = f"Timeline contradiction was previously resolved via {existing_hc.get('resolution')}."
        return result

    # ── 1. Contract start date ─────────────────────────────────────────────────
    tl = artifact.get("timeline") or artifact.get("project_timeline") or {}
    contract_info = artifact.get("contract") or artifact.get("contract_dates") or {}
    start_raw = (
        contract_info.get("contract_start_date")
        or contract_info.get("start_date")
        or contract_info.get("effective_date")
        or tl.get("contract_start_date")
        or tl.get("start_date")
        or artifact.get("contract_start_date")
        or artifact.get("start_date")
    )
    contract_start = _parse_date(start_raw)

    # Fallback A: scan earliest estimated_start_date from scope items
    if not contract_start:
        items_for_start = (artifact.get("scope_items") or []) + (artifact.get("all_records") or [])
        item_starts = []
        for it in items_for_start:
            s_val = it.get("estimated_start_date") or it.get("planned_start_date") or it.get("start_date")
            p_dt = _parse_date(s_val)
            if p_dt:
                item_starts.append(p_dt)
        if item_starts:
            contract_start = min(item_starts)

    # Fallback B: check database projects table if project_id is available
    if not contract_start and artifact.get("project_id"):
        try:
            from core.database import get_db_connection
            _cnx = get_db_connection()
            if _cnx:
                with _cnx.cursor(dictionary=True) as _c:
                    _c.execute("SELECT start_date FROM projects WHERE id = %s", (artifact["project_id"],))
                    _prow = _c.fetchone()
                    if _prow and _prow.get("start_date"):
                        contract_start = _parse_date(_prow["start_date"])
                _cnx.close()
        except Exception:
            pass

    result["contract_start"] = str(contract_start) if contract_start else None

    # ── 2. Phase durations ─────────────────────────────────────────────────────
    phases = _extract_phase_durations(artifact)
    result["phase_breakdown"] = phases
    total_phase_days = sum(p["days"] for p in phases)
    result["phase_duration_days"] = total_phase_days

    if not phases or total_phase_days < _MIN_PHASE_DAYS:
        result["explanation"] = (
            "No explicit phase durations found in this contract artifact. "
            "Timeline contradiction check not applicable."
        )
        return result
    if not contract_start:
        result["explanation"] = (
            "Contract start date not extractable from artifact. "
            "Timeline contradiction check skipped."
        )
        return result
    # ── 3. Earliest delivery/billing milestone ─────────────────────────────────
    ms_name, ms_date = _extract_earliest_billing_milestone(artifact, contract_start=contract_start)
    result["earliest_milestone_date"] = str(ms_date) if ms_date else None
    result["milestone_name"] = ms_name

    if not ms_date:
        result["explanation"] = (
            "No billing milestone dates found in this contract artifact. "
            "Timeline contradiction check not applicable."
        )
        return result
    # ── 4. Compare ────────────────────────────────────────────────────────────
    available_days = (ms_date - contract_start).days
    result["available_days"] = available_days

    # Check first phase overrun as well as total phase overrun
    first_phase = phases[0]
    first_phase_days = first_phase.get("days", total_phase_days)
    gap_first_phase = first_phase_days - available_days
    gap_total = total_phase_days - available_days

    # Build parallel scenarios for comparison and HITL selection
    scenarios_dict = _build_parallel_scenarios(
        artifact=artifact,
        contract_start=contract_start,
        phases=phases,
        earliest_ms_name=ms_name,
        earliest_ms_date=ms_date,
        available_days=available_days,
    )
    result["scenarios"] = scenarios_dict

    derived_build_end = scenarios_dict.get("derived_dates", {}).get("build_end")
    derived_go_live = scenarios_dict.get("derived_dates", {}).get("go_live") or (contract_start + timedelta(days=total_phase_days)).isoformat()
    contract_go_live = scenarios_dict.get("contract_dates", {}).get("go_live") or (ms_date.isoformat() if ms_date else None)

    build_overrun_days = (datetime.strptime(derived_build_end, "%Y-%m-%d").date() - ms_date).days if (ms_date and derived_build_end) else gap_first_phase
    go_live_overrun_days = (datetime.strptime(derived_go_live, "%Y-%m-%d").date() - datetime.strptime(contract_go_live, "%Y-%m-%d").date()).days if (contract_go_live and derived_go_live) else (total_phase_days - available_days)

    result["build_overrun_days"] = build_overrun_days
    result["go_live_gap_days"] = go_live_overrun_days
    # The primary contradiction gap is the build overrun against the first billing gate
    result["gap_days"] = build_overrun_days

    if build_overrun_days > TOLERANCE_DAYS or go_live_overrun_days > TOLERANCE_DAYS:
        result["has_contradiction"] = True
        result["severity"] = "CRITICAL"
        phase_str = "; ".join(f"{p['name']} ({p['days']}d)" for p in phases)
        reason = (
            f"CRITICAL SCHEDULE CONTRADICTION: Initial phase '{first_phase['name']}' requires {first_phase_days} calendar days, "
            f"exceeding first delivery milestone '{ms_name}' ({ms_date}) by {build_overrun_days} days. "
            f"Projected Go-Live ({derived_go_live}) exceeds contractual date ({contract_go_live}) by {go_live_overrun_days} days. "
            f"Phase breakdown: {phase_str}."
        )
        result["explanation"] = reason
        result["recommended_action"] = (
            "Human resolution required before baseline approval. "
            "Option A: Enforce billing milestone dates (compress phase durations). "
            "Option B: Enforce phase durations (push back milestone dates). "
            "Option C: Proceed provisionally with stricter milestone alerts. "
            "Agent must NOT auto-select either option."
        )
        result["warning"] = {
            "warning_type": "TIMELINE_CONFLICT",
            "severity": "CRITICAL",
            "derived_date": str(derived_go_live),
            "contract_date": str(contract_go_live),
            "tolerance_days": TOLERANCE_DAYS,
            "gap_days": go_live_overrun_days,
            "build_overrun_days": build_overrun_days,
            "message": (
                f"CRITICAL TIMELINE CONFLICT: Initial build phase completion ({derived_build_end}) exceeds milestone '{ms_name}' by {build_overrun_days} days; "
                f"projected Go-Live ({derived_go_live}) exceeds contract date ({contract_go_live}) by {go_live_overrun_days} days."
            ),
        }
    elif build_overrun_days > 0 or go_live_overrun_days > 0:
        max_gap = max(build_overrun_days, go_live_overrun_days)
        result["severity"] = "WARNING"
        result["explanation"] = (
            f"Minor schedule tension: phase overrun ({max_gap}d) is within tolerance ({TOLERANCE_DAYS}d). "
            f"No HITL block required but PM should review."
        )
        result["recommended_action"] = (
            "PM awareness recommended. Consider adding a buffer or adjusting phase plan."
        )
    else:
        result["explanation"] = (
            f"Phase durations ({total_phase_days}d) fit within the milestone window "
            f"'{ms_name}' ({available_days}d) with {abs(build_overrun_days)} day(s) of slack. No contradiction."
        )

    return result


def apply_timeline_scenario(
    artifact: Dict[str, Any],
    resolution: str,
    notes: str = "",
    user_id: Any = None,
) -> Dict[str, Any]:
    """
    FIX 1: Applies a human-selected timeline resolution (A, B, or C) to the baseline artifact.
    Replaces active phases, item forecasts, warnings, and capacity results with the chosen scenario.
    Contract dates and billing milestones remain strictly IMMUTABLE.
    """
    res_norm = resolution.upper()
    if res_norm in ("A", "ENFORCE_MILESTONE_DATES"):
        res_norm = "CONTRACT_ANCHORED"
    elif res_norm in ("B", "ENFORCE_PHASE_DURATIONS"):
        res_norm = "DURATION_ANCHORED"
    elif res_norm in ("C", "PROVISIONAL"):
        res_norm = "PROVISIONAL_STRICT"

    # Ensure scenarios are built
    hc = artifact.get("hitl_conflict") or {}
    scenarios = hc.get("scenarios")
    if not scenarios:
        det = detect(artifact)
        scenarios = det.get("scenarios") or {}

    contract_info = artifact.get("contract") or artifact.get("contract_dates") or {}
    start_str = (
        contract_info.get("contract_start_date")
        or contract_info.get("start_date")
        or artifact.get("contract_start_date")
        or date.today().isoformat()
    )
    base_start = _parse_date(start_str) or date.today()

    phases = _extract_phase_durations(artifact)
    if not phases:
        phases = [{"name": "Implementation Phase", "days": 63}]
    work_items = artifact.get("work_items") or artifact.get("scope_items") or []

    # Update hitl_conflict record
    now_iso = datetime.now(timezone.utc).isoformat()
    hc["resolution"] = res_norm
    hc["resolved_at"] = now_iso
    hc["resolved_by"] = user_id
    hc["resolution_notes"] = notes
    hc["has_contradiction"] = False

    active_warnings = artifact.get("schedule_warnings") or []
    # Filter out old timeline conflict warnings
    active_warnings = [
        w for w in active_warnings
        if w.get("warning_type") not in (
            "TIMELINE_CONFLICT",
            "TIMELINE_COMPRESSED",
            "CONTRACT_AMENDMENT_RECOMMENDED",
            "PROVISIONAL_STRICT_MONITORING",
        )
    ]

    if res_norm == "DURATION_ANCHORED":
        # OPTION B: Stated phase durations enforced
        cum_start = base_start
        new_phases = []
        for idx, p in enumerate(phases, 1):
            p_days = p.get("days", 14)
            p_end = cum_start + timedelta(days=p_days)
            new_phases.append({
                "phase_name": p.get("name"),
                "sequence": idx,
                "duration_weeks": round(p_days / 7.0, 1),
                "duration_days": p_days,
                "start_date": cum_start.isoformat(),
                "end_date": p_end.isoformat(),
                "date_provenance": "DERIVED_FROM_DURATION",
                "status": "Planned",
            })
            cum_start = p_end

        artifact["project_phases"] = new_phases
        if "timeline" in artifact:
            artifact["timeline"]["phases"] = new_phases
        if "project_timeline" in artifact:
            artifact["project_timeline"]["phases"] = new_phases

        # Phase-bound scheduling with Option B phases
        from services.deadline_inference_service import DeadlineInferenceService
        tfacts = {
            "contract_start_date": base_start.isoformat(),
            "raw_named_phases": [{"phase_name": p["phase_name"], "duration_weeks": p["duration_weeks"]} for p in new_phases],
            "headcount": artifact.get("team_headcount") or {"developers": 5},
        }
        scheduled_wis, sched_conflicts = DeadlineInferenceService.schedule_work_items(
            in_scope_items=work_items,
            milestones=artifact.get("milestones", []),
            timeline_facts=tfacts,
        )
        artifact["work_items"] = scheduled_wis
        artifact["scope_items"] = scheduled_wis

        warning_tag = "CONTRACT_AMENDMENT_RECOMMENDED"
        build_end_date = new_phases[0]["end_date"] if len(new_phases) > 0 else ""
        gl_date = new_phases[1]["end_date"] if len(new_phases) > 1 else new_phases[-1]["end_date"]
        ms_name, ms_date = _extract_earliest_billing_milestone(artifact, contract_start=base_start)
        
        # 1. Build comparison: build phase completion vs build milestone
        if ms_date and build_end_date:
            try:
                b_end_d = datetime.fromisoformat(build_end_date).date()
                b_diff = (b_end_d - ms_date).days
                if b_diff > 0:
                    active_warnings.append({
                        "warning_type": "BUILD_MILESTONE_OVERRUN",
                        "severity": "WARNING",
                        "message": f"Build completion ({build_end_date}) under stated phase durations exceeds contractual build milestone '{ms_name}' ({ms_date.isoformat()}) by {b_diff} days.",
                        "derived_build_end": build_end_date,
                        "contract_build_milestone": ms_date.isoformat(),
                    })
            except Exception:
                pass

        # 2. Go-Live comparison: derived go-live vs contract go-live date
        contract_gl_dt = None
        for m in (artifact.get("milestones") or []) + (artifact.get("payment_milestones") or []):
            if any(k in (m.get("name") or "").lower() for k in ["go-live", "go live", "acceptance", "uat sign-off"]):
                p_dt = _parse_date(m.get("planned_date") or m.get("date"))
                if p_dt and p_dt > base_start:
                    contract_gl_dt = p_dt
                    break

        gl_diff_str = ""
        if contract_gl_dt and gl_date:
            try:
                gl_d = datetime.fromisoformat(gl_date).date()
                gl_diff = (gl_d - contract_gl_dt).days
                if gl_diff > 0:
                    gl_diff_str = f" by {gl_diff} days"
            except Exception:
                pass
        
        contract_gl_str = contract_gl_dt.isoformat() if contract_gl_dt else (ms_date.isoformat() if ms_date else "contract schedule")
        active_warnings.append({
            "warning_type": warning_tag,
            "severity": "WARNING",
            "message": f"Contract amendment recommended: Go-Live is scheduled for {gl_date} under stated phase durations, exceeding contractual date ({contract_gl_str}){gl_diff_str}. Billing records remain immutable.",
            "derived_go_live": gl_date,
            "contract_billing_date": contract_gl_str,
        })
        hc["warning_tag"] = warning_tag
        hc["planning_assumption"] = "Contract amendment recommended; contract billing terms unchanged."

    elif res_norm == "CONTRACT_ANCHORED":
        # OPTION A: Contract billing dates enforced, phases compressed proportionally
        ms_name, ms_date = _extract_earliest_billing_milestone(artifact, contract_start=base_start)
        compressed_end = ms_date if ms_date else (base_start + timedelta(days=21))
        comp_days = max(7, (compressed_end - base_start).days)
        comp_weeks = max(1.0, round(comp_days / 7.0, 1))

        total_orig_days = sum(p.get("days", 14) for p in phases) or 1
        comp_ratio = comp_days / total_orig_days if total_orig_days > 0 else 1.0
        cum_start = base_start
        new_phases = []
        for idx, p in enumerate(phases, 1):
            p_days = max(1, round(p.get("days", 14) * comp_ratio))
            p_end = cum_start + timedelta(days=p_days)
            new_phases.append({
                "phase_name": p.get("name"),
                "sequence": idx,
                "duration_weeks": round(p_days / 7.0, 1),
                "duration_days": p_days,
                "start_date": cum_start.isoformat(),
                "end_date": p_end.isoformat(),
                "date_provenance": "CONTRACT_ANCHORED_COMPRESSED",
                "status": "Planned",
            })
            cum_start = p_end

        if not new_phases:
            new_phases = [
                {
                    "phase_name": phases[0].get("name") if phases else "Build Phase",
                    "sequence": 1,
                    "duration_weeks": comp_weeks,
                    "duration_days": comp_days,
                    "start_date": base_start.isoformat(),
                    "end_date": compressed_end.isoformat(),
                    "date_provenance": "CONTRACT_ANCHORED_COMPRESSED",
                    "status": "Planned",
                }
            ]

        artifact["project_phases"] = new_phases
        if "timeline" in artifact:
            artifact["timeline"]["phases"] = new_phases
        if "project_timeline" in artifact:
            artifact["project_timeline"]["phases"] = new_phases

        from services.deadline_inference_service import DeadlineInferenceService
        tfacts = {
            "contract_start_date": base_start.isoformat(),
            "raw_named_phases": [{"phase_name": p["phase_name"], "duration_weeks": p["duration_weeks"]} for p in new_phases],
            "headcount": artifact.get("team_headcount") or {"developers": 5},
        }
        scheduled_wis, sched_conflicts = DeadlineInferenceService.schedule_work_items(
            in_scope_items=work_items,
            milestones=artifact.get("milestones", []),
            timeline_facts=tfacts,
        )
        artifact["work_items"] = scheduled_wis
        artifact["scope_items"] = scheduled_wis

        warning_tag = "TIMELINE_COMPRESSED"
        active_warnings.append({
            "warning_type": warning_tag,
            "severity": "CRITICAL",
            "message": f"Timeline compressed: Phase durations compressed to fit billing window ({compressed_end.isoformat()}). Substantial developer capacity shortfall noted.",
            "compressed_end_date": compressed_end.isoformat(),
        })
        hc["warning_tag"] = warning_tag
        hc["planning_assumption"] = "Milestone dates strictly enforced; developer capacity must be expanded or scope compressed."

    else:
        # OPTION C: Provisional with strict alerts
        warning_tag = "PROVISIONAL_STRICT_MONITORING"
        active_warnings.append({
            "warning_type": warning_tag,
            "severity": "WARNING",
            "message": "Proceeding provisionally without altering baseline or contract dates. Automated execution alerts flag all deliverables exceeding original milestone dates.",
        })
        hc["warning_tag"] = warning_tag
        hc["planning_assumption"] = "Proceeding provisionally; alerts track against stricter milestone dates."

    artifact["schedule_warnings"] = active_warnings
    artifact["hitl_conflict"] = hc
    artifact["requires_hitl"] = False

    # Store planning assumption in artifact assumptions
    assumptions = artifact.get("assumptions_and_configuration") or artifact.get("assumptions") or []
    if hc.get("planning_assumption") and hc["planning_assumption"] not in assumptions:
        assumptions.append(hc["planning_assumption"])
    artifact["assumptions_and_configuration"] = assumptions
    artifact["assumptions"] = assumptions

    # Recompute summary counts
    from core.baseline_config import compute_baseline_summary_counts
    artifact["summary"] = compute_baseline_summary_counts(artifact)

    return artifact
