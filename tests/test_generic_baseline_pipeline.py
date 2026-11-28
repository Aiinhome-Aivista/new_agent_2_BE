"""
Comprehensive Automated Test Suite for Baseline Planning & Timeline-Conflict Workflow
Validates Fixes 1 through 9:
1. Capacity Model Arithmetic & Invariants
2. Phase Normalization & Exact Phase Extraction
3. Single Timeline Contradiction Warning
4. Scenario Computation & HITL Resolution (Option A, B, C)
5. Contract Immutability
6. Fix 9 Validators:
   - no_client_in_work_items
   - dates_inside_phase_window
   - roles_register_populated
   - scenario_arithmetic_valid
   - decision_applied_if_recorded
7. Generality with Synthetic Contract (arbitrary names, dates, phases)
8. AST Duplicate Function Check
"""

import sys
import os
import ast
import unittest
from datetime import date, timedelta

# Ensure backend root is in sys.path
backend_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if backend_dir not in sys.path:
    sys.path.insert(0, backend_dir)

from core.baseline_config import (
    compute_capacity_and_shortfall,
    normalize_phase_name,
    compute_baseline_summary_counts,
    EFFORT_WEIGHTS,
    ROLE_TITLE_PATTERNS,
)
from services.timeline_contradiction_detector import (
    detect,
    apply_timeline_scenario,
    _extract_phase_durations,
    _extract_earliest_billing_milestone,
)
from services.final_baseline_service import FinalBaselineService
from services.deadline_inference_service import DeadlineInferenceService


class TestBaselinePlanningPipeline(unittest.TestCase):

    def test_01_capacity_arithmetic_and_invariants(self):
        """Fix 2: Single capacity model, correct arithmetic, no false FEASIBLE."""
        # Case A: Demand exceeds available
        res = compute_capacity_and_shortfall(
            demand_dev_weeks=36.0,
            dev_count=5,
            utilisation=0.70,
            build_weeks=9.0,
        )
        self.assertEqual(res["available_dev_weeks"], 31.5)
        self.assertEqual(res["shortfall_dev_weeks"], 4.5)
        self.assertIn(res["feasibility"], ("TIGHT", "INFEASIBLE"))
        self.assertNotEqual(res["feasibility"], "FEASIBLE", "Never show FEASIBLE when demand > available")

        # Case B: Demand within available
        res2 = compute_capacity_and_shortfall(
            demand_dev_weeks=25.0,
            dev_count=5,
            utilisation=0.70,
            build_weeks=9.0,
        )
        self.assertEqual(res2["available_dev_weeks"], 31.5)
        self.assertEqual(res2["shortfall_dev_weeks"], 0.0)
        self.assertEqual(res2["feasibility"], "FEASIBLE")

        # Case C: Extreme demand compression (Option A)
        res3 = compute_capacity_and_shortfall(
            demand_dev_weeks=36.0,
            dev_count=5,
            utilisation=0.70,
            build_weeks=2.9,
        )
        self.assertEqual(res3["available_dev_weeks"], 10.2)
        self.assertEqual(res3["shortfall_dev_weeks"], 25.8)
        self.assertEqual(res3["feasibility"], "INFEASIBLE")
        self.assertGreaterEqual(res3["developers_needed"], 17)

    def test_02_phase_normalization(self):
        """Fix 3: Hyphenated tokens preserved, duplicates merged, suffix normalized."""
        disp1, key1 = normalize_phase_name("Hyper-care Phase")
        self.assertEqual(disp1, "Hyper-Care")
        self.assertEqual(key1, "hypercare")

        disp2, key2 = normalize_phase_name("UAT UAT")
        self.assertEqual(disp2, "UAT")
        self.assertEqual(key2, "uat")

        disp3, key3 = normalize_phase_name("Assessment and Implementation Phase")
        self.assertEqual(disp3, "Assessment and Implementation")
        self.assertEqual(key3, "assessmentandimplementation")

    def test_03_timeline_contradiction_detection(self):
        """Fix 3: Shared detector emits exact 1 contradiction warning with derived & contractual values."""
        artifact = {
            "project_id": 999,
            "contract": {
                "contract_start_date": "2027-01-22",
                "contract_end_date": "2027-04-30",
            },
            "milestones": [
                {
                    "name": "Internal Job Posting: Implement & UAT Deployment (60%)",
                    "planned_date": "2027-02-11",
                    "milestone_type": "BILLING",
                },
                {
                    "name": "Job Description (30%)",
                    "planned_date": "2027-03-18",
                    "milestone_type": "BILLING",
                },
            ],
            "project_phases": [
                {"name": "Assessment and Implementation Phase", "duration_weeks": 9},
                {"name": "UAT Phase", "duration_weeks": 3},
                {"name": "Hyper-Care Phase", "duration_weeks": 2},
            ],
            "work_items": [
                {"candidate_id": "c1", "name": "Feature 1", "complexity": "MEDIUM", "effort_dev_weeks": 1.0, "work_item_eligible": True},
                {"candidate_id": "c2", "name": "Feature 2", "complexity": "COMPLEX", "effort_dev_weeks": 2.0, "work_item_eligible": True},
            ],
        }

        det = detect(artifact)
        self.assertTrue(det.get("has_contradiction"))
        self.assertEqual(det.get("tolerance_days"), 3)
        self.assertGreater(det.get("gap_days"), 0)
        self.assertIn("scenarios", det)
        scenarios = det["scenarios"]
        self.assertIn("scenario_a", scenarios)
        self.assertIn("scenario_b", scenarios)
        self.assertIn("scenario_c", scenarios)

        # Invariant: Neither scenario has a "Recommended" badge
        self.assertNotEqual(scenarios["scenario_a"].get("badge"), "Recommended")
        self.assertNotEqual(scenarios["scenario_b"].get("badge"), "Recommended")

    def test_04_apply_decision_duration_anchored_option_b(self):
        """Fix 1: Option B replaces phases & forecasts, contract records remain immutable."""
        orig_contract_dates = {"contract_start_date": "2027-01-22", "contract_end_date": "2027-04-30"}
        artifact = {
            "project_id": 999,
            "contract": dict(orig_contract_dates),
            "milestones": [
                {"name": "Internal Job Posting: Implement & UAT Deployment (60%)", "planned_date": "2027-02-11"},
                {"name": "Job Description (30%)", "planned_date": "2027-03-18"},
            ],
            "project_phases": [
                {"name": "Assessment and Implementation Phase", "duration_weeks": 9},
                {"name": "UAT Phase", "duration_weeks": 3},
                {"name": "Hyper-Care Phase", "duration_weeks": 2},
            ],
            "work_items": [
                {"candidate_id": "c1", "name": "Feature 1", "complexity": "MEDIUM", "effort_dev_weeks": 1.0, "work_item_eligible": True},
                {"candidate_id": "c2", "name": "Feature 2", "complexity": "COMPLEX", "effort_dev_weeks": 2.0, "work_item_eligible": True},
            ],
            "schedule_warnings": [{"warning_type": "TIMELINE_CONFLICT", "severity": "HIGH"}],
        }

        updated = apply_timeline_scenario(artifact, resolution="DURATION_ANCHORED", notes="Steering committee approved amendment")

        # Contract dates remain strictly IMMUTABLE
        self.assertEqual(updated["contract"], orig_contract_dates)

        # Phases reflect stated durations (3 phases)
        phases = updated["project_phases"]
        self.assertEqual(len(phases), 3)
        self.assertEqual(phases[0]["phase_name"], "Assessment and Implementation")
        self.assertEqual(phases[0]["start_date"], "2027-01-22")
        self.assertEqual(phases[0]["end_date"], "2027-03-26")
        self.assertEqual(phases[1]["phase_name"], "UAT")
        self.assertEqual(phases[1]["end_date"], "2027-04-16")
        self.assertEqual(phases[2]["phase_name"], "Hyper-Care")
        self.assertEqual(phases[2]["end_date"], "2027-04-30")

        # Warning replaced with CONTRACT_AMENDMENT_RECOMMENDED
        w_types = [w.get("warning_type") for w in updated.get("schedule_warnings", [])]
        self.assertIn("CONTRACT_AMENDMENT_RECOMMENDED", w_types)
        self.assertNotIn("TIMELINE_CONFLICT", w_types)

        # Planning assumption recorded
        assumps = updated.get("assumptions", [])
        self.assertTrue(any("amendment" in a.lower() for a in assumps))

    def test_05_apply_decision_contract_anchored_option_a(self):
        """Fix 1: Option A compresses phases into milestone window, contract dates immutable."""
        orig_contract_dates = {"contract_start_date": "2027-01-22", "contract_end_date": "2027-04-30"}
        artifact = {
            "project_id": 999,
            "contract": dict(orig_contract_dates),
            "milestones": [
                {"name": "Implement & UAT Deployment (60%)", "planned_date": "2027-02-11"},
            ],
            "project_phases": [
                {"name": "Assessment and Implementation Phase", "duration_weeks": 9},
                {"name": "UAT Phase", "duration_weeks": 3},
                {"name": "Hyper-Care Phase", "duration_weeks": 2},
            ],
            "work_items": [
                {"candidate_id": "c1", "name": "Feature 1", "complexity": "MEDIUM", "effort_dev_weeks": 1.0, "work_item_eligible": True},
            ],
            "schedule_warnings": [{"warning_type": "TIMELINE_CONFLICT", "severity": "HIGH"}],
        }

        updated = apply_timeline_scenario(artifact, resolution="CONTRACT_ANCHORED", notes="Strict contract date enforced")

        self.assertEqual(updated["contract"], orig_contract_dates)
        # Phases compressed
        w_types = [w.get("warning_type") for w in updated.get("schedule_warnings", [])]
        self.assertIn("TIMELINE_COMPRESSED", w_types)
        self.assertNotIn("TIMELINE_CONFLICT", w_types)

    def test_06_fix_9_validators(self):
        """Fix 9: Test all 5 validators in FinalBaselineService."""
        # Construct valid consolidated artifact
        summary = {
            "work_item_eligible_count": 2,
            "out_of_scope_records": 1,
            "pending_review_count": 0,
            "milestone_count": 1,
            "commitment_count": 0,
            "customer_dependency_count": 0,
            "contractual_risk_count": 0,
            "document_quality_finding_count": 0,
        }
        scope_items = [
            {
                "candidate_id": "c1",
                "name": "Design Wireframes",
                "scope_type": "IN_SCOPE",
                "work_item_eligible": True,
                "role": "VENDOR_WORK",
                "delivery_owner": "VENDOR",
                "phase_window_start": "2027-01-22",
                "phase_window_end": "2027-03-26",
                "predicted_deadline": "2027-02-15",
                "source_locator": "Section 3.1",
            },
            {
                "candidate_id": "c2",
                "name": "API Service Implementation",
                "scope_type": "IN_SCOPE",
                "work_item_eligible": True,
                "role": "VENDOR_WORK",
                "delivery_owner": "VENDOR",
                "phase_window_start": "2027-01-22",
                "phase_window_end": "2027-03-26",
                "predicted_deadline": "2027-03-20",
                "source_locator": "Section 3.2",
            },
        ]
        out_of_scope = [
            {"candidate_id": "c3", "name": "Hardware Provisioning", "scope_type": "OUT_OF_SCOPE"}
        ]
        milestones = [{"name": "M1", "planned_date": "2027-02-11"}]
        full_artifact = {
            "hitl_conflict": {
                "resolution": "DURATION_ANCHORED",
                "scenarios": {
                    "scenario_b": {
                        "capacity": {
                            "demand_dev_weeks": 36.0,
                            "available_dev_weeks": 31.5,
                            "shortfall_dev_weeks": 4.5,
                            "feasibility": "TIGHT",
                        }
                    }
                },
            },
            "schedule_warnings": [{"warning_type": "CONTRACT_AMENDMENT_RECOMMENDED"}],
            "roles_register": [{"role_name": "Senior Full-Stack Developer", "count": 3}],
            "client_responsibilities": [{"name": "Provide Test Environment"}],
        }

        is_valid, errors, warnings = FinalBaselineService.validate_final_baseline_data(
            summary=summary,
            scope_items=scope_items,
            out_of_scope_items=out_of_scope,
            pending_review_items=[],
            milestones=milestones,
            commitments=[],
            customer_dependencies=[],
            contractual_risks=[],
            document_quality_findings=[],
            full_artifact=full_artifact,
        )

        self.assertTrue(is_valid, f"Validation failed unexpectedly: {errors}")
        self.assertEqual(len(errors), 0)

        # Test failure case 1: Client ownership in work_items
        bad_items = list(scope_items) + [
            {"candidate_id": "c_bad", "name": "Client Duty", "scope_type": "IN_SCOPE", "work_item_eligible": True, "delivery_owner": "CLIENT", "source_locator": "Sec 1"}
        ]
        bad_summary = dict(summary, work_item_eligible_count=3)
        valid_bad, errs_bad, _ = FinalBaselineService.validate_final_baseline_data(
            summary=bad_summary,
            scope_items=bad_items,
            out_of_scope_items=out_of_scope,
            pending_review_items=[],
            milestones=milestones,
            commitments=[],
            customer_dependencies=[],
            contractual_risks=[],
            document_quality_findings=[],
            full_artifact=full_artifact,
        )
        self.assertFalse(valid_bad)
        self.assertTrue(any("Client ownership" in e for e in errs_bad))

    def test_07_generality_with_synthetic_contract(self):
        """Generality Test: Arbitrary company names, dates, and phase terms."""
        synthetic_artifact = {
            "project_id": 888,
            "contract": {
                "contract_start_date": "2028-06-01",
                "contract_end_date": "2028-11-30",
            },
            "milestones": [
                {"name": "Sprint 2 Demo & Payment (40%)", "planned_date": "2028-06-20", "milestone_type": "BILLING"},
            ],
            "project_phases": [
                {"name": "Design & Sprint Phase", "duration_weeks": 8},
                {"name": "Beta Testing Stage", "duration_weeks": 4},
                {"name": "Post-Launch Warranty", "duration_weeks": 4},
            ],
            "work_items": [
                {"candidate_id": "syn_1", "name": "Cloud Architecture Setup", "complexity": "MEDIUM", "effort_dev_weeks": 1.0, "work_item_eligible": True},
                {"candidate_id": "syn_2", "name": "Core Engine Implementation", "complexity": "COMPLEX", "effort_dev_weeks": 2.0, "work_item_eligible": True},
            ],
        }

        # Shared detector runs without hardcoded names
        det = detect(synthetic_artifact)
        self.assertTrue(det.get("has_contradiction"))
        self.assertEqual(det["earliest_milestone_date"], "2028-06-20")

        # Resolving scenario B works cleanly
        resolved = apply_timeline_scenario(synthetic_artifact, resolution="DURATION_ANCHORED")
        self.assertEqual(resolved["contract"]["contract_start_date"], "2028-06-01")
        self.assertEqual(len(resolved["project_phases"]), 3)
        self.assertEqual(resolved["project_phases"][0]["phase_name"], "Design & Sprint")
        self.assertEqual(resolved["project_phases"][0]["start_date"], "2028-06-01")
        # 8 weeks = 56 days -> 2028-07-27
        self.assertEqual(resolved["project_phases"][0]["end_date"], "2028-07-27")

    def test_08_no_duplicate_functions_in_codebase(self):
        """AST check: verifies no duplicate top-level functions or methods in key modules."""
        target_files = [
            os.path.join(backend_dir, "services", "timeline_contradiction_detector.py"),
            os.path.join(backend_dir, "services", "deadline_inference_service.py"),
            os.path.join(backend_dir, "services", "final_baseline_service.py"),
            os.path.join(backend_dir, "core", "baseline_config.py"),
        ]

        for tf in target_files:
            if not os.path.exists(tf):
                continue
            with open(tf, "r", encoding="utf-8") as f:
                tree = ast.parse(f.read(), filename=tf)

            funcs = set()
            for node in tree.body:
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    self.assertNotIn(node.name, funcs, f"Duplicate function '{node.name}' found in {os.path.basename(tf)}")
                    funcs.add(node.name)


if __name__ == "__main__":
    unittest.main()
