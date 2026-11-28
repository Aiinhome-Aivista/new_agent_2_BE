"""
Automated Verification Suite for Leading Indicators & Post-Baseline Hardening
Tests:
1. Fuzzy matching test: MoM states "MFR form digitization is 80% done" -> matches "Internal Job Posting - Digitization of MFR form" and updates to 80%.
2. Client dependency isolation test: MoM states "Azure Dev access granted" -> marks ONLY infrastructure/access dependency as RECEIVED; Brand Guidelines and Portal Content remain pending.
3. Milestone isolation test: MoM states "Milestone 1 completed" -> marks ONLY Milestone 1 as COMPLETED, leaving Milestones 2 and 3 untouched.
4. Working-day SLA test: Deliverable submitted on Friday -> 3-working-day deemed acceptance deadline computes to Wednesday (not Monday).
5. Silent project sweep test: Active project with no MoM uploaded for 16 days triggers STALE_DATA via evaluate_stale_projects without requiring a new upload.
6. Blanket scope-creep test: MoM requests "Add iOS mobile app support" (flagged with is_out_of_scope=True) -> produces exactly ONE deduplicated SCOPE_CREEP alert.
"""

import os
import sys
from datetime import date, datetime
from typing import Any, Dict, List
import unittest
from unittest.mock import MagicMock

# Ensure new_agent_2_BE is on sys.path
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from services.leading_indicator_engine import LeadingIndicatorEngine
from services.deadline_inference_service import DeadlineInferenceService


class TestLeadingIndicatorsHardening(unittest.TestCase):

    def test_1_fuzzy_matching_work_item(self):
        """
        Test 1: Fuzzy matching
        MoM states 'MFR form digitization is 80% done' ->
        Correctly matches baseline item 'Internal Job Posting - Digitization of MFR form'
        and updates progress to 80%.
        """
        work_items = [
            {
                "id": "wi_001",
                "name": "Internal Job Posting - Digitization of MFR form",
                "status": "NOT_STARTED",
                "percent_complete": 0.0,
                "effort_dev_weeks": 1.0,
            },
            {
                "id": "wi_002",
                "name": "Employee Collaboration - Announcements & Events",
                "status": "NOT_STARTED",
                "percent_complete": 0.0,
                "effort_dev_weeks": 1.0,
            }
        ]
        activities = [
            {
                "activity": "MFR form digitization is 80% done",
                "percent_complete": 80.0,
                "status": "IN_PROGRESS",
            }
        ]
        doc_date = date(2027, 2, 15)
        doc_text = "status update meeting: mfr form digitization is 80% done. employee collaboration has not started."

        LeadingIndicatorEngine._match_mom_evidence(
            doc_date=doc_date,
            doc_text=doc_text,
            activities=activities,
            work_items=work_items,
            client_deps=[],
            milestones=[],
        )

        matched_item = work_items[0]
        self.assertEqual(matched_item["id"], "wi_001")
        self.assertEqual(matched_item["percent_complete"], 80.0)
        self.assertEqual(matched_item["status"], "IN_PROGRESS")
        self.assertEqual(matched_item["last_evidence_date"], "2027-02-15")

        # Second item should remain untouched
        self.assertEqual(work_items[1]["percent_complete"], 0.0)
        self.assertEqual(work_items[1]["status"], "NOT_STARTED")

    def test_2_client_dependency_isolation(self):
        """
        Test 2: Client dependency isolation
        MoM states 'Azure Dev access granted' ->
        Marks ONLY the infrastructure/access dependency as RECEIVED;
        Brand Guidelines and Portal Content remain pending.
        """
        client_deps = [
            {
                "id": "dep_01",
                "name": "Azure Dev access",
                "dependency_type": "ENVIRONMENT_ACCESS",
                "status": "PENDING",
            },
            {
                "id": "dep_02",
                "name": "Brand Guidelines",
                "dependency_type": "ASSET_DELIVERY",
                "status": "PENDING",
            },
            {
                "id": "dep_03",
                "name": "Portal Content",
                "dependency_type": "ASSET_DELIVERY",
                "status": "PENDING",
            }
        ]
        doc_date = date(2027, 2, 10)
        doc_text = "Minutes of Meeting: Azure Dev access granted by client infrastructure team. Waiting for brand guidelines and portal content."

        LeadingIndicatorEngine._match_mom_evidence(
            doc_date=doc_date,
            doc_text=doc_text,
            activities=[],
            work_items=[],
            client_deps=client_deps,
            milestones=[],
        )

        self.assertEqual(client_deps[0]["status"], "RECEIVED")
        self.assertEqual(client_deps[0]["received_date"], "2027-02-10")

        # Crucial isolation check: Brand Guidelines & Portal Content MUST NOT bleed into RECEIVED
        self.assertEqual(client_deps[1]["status"], "PENDING")
        self.assertIsNone(client_deps[1].get("received_date"))

        self.assertEqual(client_deps[2]["status"], "PENDING")
        self.assertIsNone(client_deps[2].get("received_date"))

    def test_3_milestone_isolation(self):
        """
        Test 3: Milestone isolation
        MoM states 'Milestone 1 completed' ->
        Marks ONLY Milestone 1 as COMPLETED, leaving Milestones 2 and 3 untouched.
        """
        milestones = [
            {
                "id": "ms_1",
                "name": "Milestone 1 - Assessment & Kickoff",
                "status": "OPEN",
                "target_date": "2027-02-11",
            },
            {
                "id": "ms_2",
                "name": "Milestone 2 - Build & Configuration",
                "status": "OPEN",
                "target_date": "2027-03-18",
            },
            {
                "id": "ms_3",
                "name": "Milestone 3 - UAT & Go-Live",
                "status": "OPEN",
                "target_date": "2027-04-30",
            }
        ]
        doc_date = date(2027, 2, 11)
        doc_text = "The committee confirmed that Milestone 1 completed on time. Milestone 2 and Milestone 3 remain underway."

        LeadingIndicatorEngine._match_mom_evidence(
            doc_date=doc_date,
            doc_text=doc_text,
            activities=[],
            work_items=[],
            client_deps=[],
            milestones=milestones,
        )

        self.assertEqual(milestones[0]["status"], "COMPLETED")
        self.assertEqual(milestones[1]["status"], "OPEN")
        self.assertEqual(milestones[2]["status"], "OPEN")

    def test_4_working_day_sla_calculation(self):
        """
        Test 4: Working-day SLA
        Deliverable submitted on Friday ->
        3-working-day deemed acceptance deadline computes to Wednesday (not Monday).
        """
        # Friday, 2027-02-05 (weekday = 4)
        friday_submission = date(2027, 2, 5)
        self.assertEqual(friday_submission.weekday(), 4)

        sla_working_days = 3
        deadline = DeadlineInferenceService.add_working_days(friday_submission, sla_working_days)

        # Expected: Friday -> Mon (1) -> Tue (2) -> Wed (3) = 2027-02-10 (weekday = 2)
        expected_wednesday = date(2027, 2, 10)
        self.assertEqual(deadline, expected_wednesday)
        self.assertEqual(deadline.weekday(), 2)  # Wednesday

        # Also verify via evaluate C5 commitment check
        commitments = [
            {
                "name": "Deliverable Review & Deemed Acceptance SLA",
                "commitment_type": "TRIGGER_BASED",
                "sla_days": 3,
                "owner": "CLIENT",
            }
        ]
        plan_snapshot = {
            "contract": {"start_date": "2027-01-22", "end_date": "2027-04-30"},
            "work_items": [],
            "client_dependencies": [],
            "milestones": [],
            "commitments": commitments,
        }
        res = LeadingIndicatorEngine.evaluate(
            project_id=1,
            document_id=1,
            document_text="Design documentation was submitted for review today.",
            document_date=friday_submission,
            plan_snapshot=plan_snapshot,
        )
        c5_alerts = [a for a in res["alerts"] if a.get("alert_type") == "COMMITMENT_HEALTH"]
        self.assertTrue(len(c5_alerts) >= 1)
        self.assertEqual(c5_alerts[0]["problem_date"], "2027-02-10")

    def test_5_silent_project_sweep(self):
        """
        Test 5: Silent project sweep
        Active project with no MoM uploaded for 16 days triggers STALE_DATA
        via evaluate_stale_projects without requiring a new upload.
        """
        mock_cursor = MagicMock()
        # Mock active projects
        mock_cursor.fetchall.return_value = [
            {"id": 88, "name": "Global ERP Rollout", "created_at": datetime(2027, 1, 1)}
        ]
        # Mock last document date: 2027-02-01 (16 days before 2027-02-17)
        # First call is for documents, second call checks existing open tracker item
        mock_cursor.fetchone.side_effect = [
            {"latest_doc_dt": datetime(2027, 2, 1)},  # documents query
            None,  # existing open tracker item query (None = not duplicate)
        ]

        server_date = date(2027, 2, 17)
        stale_cadence_days = 14

        alerts = LeadingIndicatorEngine.evaluate_stale_projects(
            db_cursor=mock_cursor,
            server_date=server_date,
            stale_cadence_days=stale_cadence_days,
        )

        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0]["alert_type"], "STALE_DATA")
        self.assertEqual(alerts[0]["project_id"], 88)
        self.assertIn("No MoM or progress update processed for 16 calendar days", alerts[0]["what"])

    def test_6_blanket_scope_creep(self):
        """
        Test 6: Blanket scope-creep
        MoM requests 'Add iOS mobile app support' (not listed in explicit out_of_scope_records,
        caught by ReconciliationAgent as is_out_of_scope=True) ->
        Produces exactly ONE deduplicated SCOPE_CREEP alert.
        """
        plan_snapshot = {
            "contract": {"start_date": "2027-01-22", "end_date": "2027-04-30"},
            "work_items": [],
            "client_dependencies": [],
            "milestones": [],
            "commitments": [],
            "out_of_scope_records": [],  # no explicit match
        }
        reconciliation_results = [
            {
                "item_name": "Add iOS mobile app support",
                "is_out_of_scope": True,
                "risk_category": "SCOPE_CREEP",
                "risk_level": "HIGH",
                "risk_score": 80,
                "description": "Blanket contractual exclusion: Mobile apps not enumerated in signed baseline scope.",
            }
        ]
        activities = [
            {
                "name": "Add iOS mobile app support",
                "is_out_of_scope": True,
                "risk_category": "SCOPE_CREEP",
            }
        ]

        res = LeadingIndicatorEngine.evaluate(
            project_id=1,
            document_id=1,
            document_text="Client asked the team to add iOS mobile app support for executive reviews.",
            document_date=date(2027, 2, 20),
            extracted_activities=activities,
            plan_snapshot=plan_snapshot,
            reconciliation_results=reconciliation_results,
        )

        scope_creep_alerts = [a for a in res["alerts"] if a.get("alert_type") == "SCOPE_CREEP"]
        # Exactly one deduplicated alert must be generated
        self.assertEqual(len(scope_creep_alerts), 1)
        self.assertEqual(scope_creep_alerts[0]["subject"], "Scope Creep Risk: Add iOS mobile app support")
        self.assertEqual(scope_creep_alerts[0]["severity"], "HIGH")


if __name__ == "__main__":
    unittest.main()
