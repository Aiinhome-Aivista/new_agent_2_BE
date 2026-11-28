import pytest
import os
import sys

# Ensure backend root is on sys.path
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from core.dtos import to_lean_baseline_ui_dto, BaselineUIDTO
from core.baseline_config import CAPACITY_UTILISATION, RECALIBRATED_EFFORT_WEIGHTS
from services.final_baseline_service import FinalBaselineService
from services.scope_deduplicator import ScopeDeduplicator
from services.deadline_inference_service import DeadlineInferenceService
from services.timeline_contradiction_detector import detect


class TestUIDTOAndClassificationFixes:

    def test_01_lean_ui_dto_preserves_evidence_and_strips_audit(self):
        """Verify Part 1: Lean UI DTO strips heavy debug dumps while preserving UI extraction evidence."""
        mock_artifact = {
            "id": 101,
            "project_id": 7,
            "version": 1,
            "status": "DRAFT",
            "artifact_status": "READY",
            "field_semantics": {"internal": "debug_data"},
            "claims_evidence": [{"claim": "something", "offsets": [0, 10]}],
            "contract": {
                "contract_start_date": "2027-01-22",
                "contract_end_date": "2027-04-30",
                "production_support_end_date": "2027-04-30",
                "project_duration_weeks": 14.0,
                "date_evidence": [{"event_name": "Contract Start", "normalized_date": "2027-01-22"}]
            },
            "summary": {
                "total_candidates": 87,
                "work_items": 87,
                "work_item_eligible_count": 87,
            },
            "work_items": [
                {
                    "candidate_id": "c_001",
                    "name": "Employee Collaboration - Landing page",
                    "description": "Configurable landing page with corporate announcement tiles.",
                    "evidence_text": "Vendor shall configure landing page with announcement tiles.",
                    "source_quotation": "Vendor shall configure landing page with announcement tiles.",
                    "source_section": "Scope of Services",
                    "source_locator": "chunk_3",
                    "scope_type": "IN_SCOPE",
                    "phase": "BUILD",
                    "complexity": "SIMPLE",
                    "effort_dev_weeks": 0.35,
                    "confidence": 0.85,
                    "confidence_score": 0.85,
                    "estimation_basis": "Standard velocity estimate for SIMPLE deliverable.",
                    "date_provenance": "AI_ESTIMATED",
                    "internal_window_id": "win_123",
                    "raw_text_offset_start": 450,
                }
            ],
            "milestones": [{"name": "Milestone 1", "planned_date": "2027-02-11"}],
        }

        lean = to_lean_baseline_ui_dto(mock_artifact, project_id=7)

        # 1. Audit fields are stripped from top level
        assert "field_semantics" not in lean
        assert "claims_evidence" not in lean
        assert "contract_dates" not in lean

        # 2. In-scope work item preserves all evidence fields for UI 'AI Extraction Details'
        wi = lean["work_items"][0]
        assert wi["candidate_id"] == "c_001"
        assert wi["name"] == "Employee Collaboration - Landing page"
        assert wi["description"] == "Configurable landing page with corporate announcement tiles."
        assert wi["evidence_text"] == "Vendor shall configure landing page with announcement tiles."
        assert wi["source_quotation"] == "Vendor shall configure landing page with announcement tiles."
        assert wi["source_section"] == "Scope of Services"
        assert wi["source_locator"] == "chunk_3"
        assert wi["confidence"] == 0.85
        assert wi["effort_dev_weeks"] == 0.35
        assert wi["estimation_basis"] == "Standard velocity estimate for SIMPLE deliverable."
        assert wi["date_provenance"] == "AI_ESTIMATED"

        # 3. Internal offset fields are stripped from items
        assert "internal_window_id" not in wi
        assert "raw_text_offset_start" not in wi

        # 4. Scope items mirrors work items for frontend backwards compatibility
        assert len(lean["scope_items"]) == 1
        assert lean["scope_items"][0]["candidate_id"] == "c_001"

    def test_02_step10_validation_reconciliation(self):
        """Verify Bug 1: Validation passes cleanly when singular and plural summary counts exist."""
        summary = {
            "work_item_eligible_count": 2,
            "out_of_scope_records": 1,
            "pending_review_count": 0,
            "milestone_count": 1,
            "milestones_count": 1,
            "commitment_count": 1,
            "commitments_count": 1,
            "customer_dependency_count": 1,
            "customer_dependencies_count": 1,
            "contractual_risk_count": 0,
            "contractual_risks_count": 0,
            "document_quality_finding_count": 0,
            "document_quality_findings_count": 0,
        }
        scope_items = [
            {"candidate_id": "c1", "scope_type": "IN_SCOPE", "work_item_eligible": True, "deadline_type": "AI_ESTIMATED", "source_locator": "chunk_0"},
            {"candidate_id": "c2", "scope_type": "IN_SCOPE", "work_item_eligible": True, "deadline_type": "AI_ESTIMATED", "source_quotation": "Text"},
        ]
        out_of_scope = [{"candidate_id": "c3", "scope_type": "OUT_OF_SCOPE"}]
        pending = []
        milestones = [{"name": "M1"}]
        commitments = [{"name": "C1"}]
        deps = [{"name": "D1"}]
        risks = []
        findings = []

        is_valid, errors, warnings = FinalBaselineService.validate_final_baseline_data(
            summary=summary,
            scope_items=scope_items,
            out_of_scope_items=out_of_scope,
            pending_review_items=pending,
            milestones=milestones,
            commitments=commitments,
            customer_dependencies=deps,
            contractual_risks=risks,
            document_quality_findings=findings,
            expected_milestones_present=True,
        )

        assert is_valid is True
        assert len(errors) == 0

    def test_03_cross_section_phase_deliverable_deduplication(self):
        """Verify Bug 3: Cross-section phase deliverables consolidate on core stems."""
        # 1. Data model
        cand_a = {"name": "Design logical and physical data model", "record_type": "Deliverable", "scope_status": "IN_SCOPE"}
        cand_b = {"name": "Design data model", "record_type": "Vendor Responsibility", "scope_status": "IN_SCOPE"}
        can_merge, reason, score = ScopeDeduplicator.can_merge(cand_a, cand_b)
        assert can_merge is True
        assert "data model" in reason

        # 2. Training materials
        cand_c = {"name": "Develop User Training materials", "record_type": "Deliverable", "scope_status": "IN_SCOPE"}
        cand_d = {"name": "Update/build training materials", "record_type": "Deliverable", "scope_status": "IN_SCOPE"}
        can_merge2, reason2, score2 = ScopeDeduplicator.can_merge(cand_c, cand_d)
        assert can_merge2 is True
        assert "training materials" in reason2

        # 3. Work plan
        cand_e = {"name": "Develop a detailed work plan for the project", "record_type": "Vendor Responsibility", "scope_status": "IN_SCOPE"}
        cand_f = {"name": "Project plan", "record_type": "Deliverable", "scope_status": "IN_SCOPE"}
        can_merge3, reason3, score3 = ScopeDeduplicator.can_merge(cand_e, cand_f)
        assert can_merge3 is True
        assert "work plan" in reason3

    def test_04_phase_classification_precedence(self):
        """Verify Bug 5: Heading/prefix precedence overrules body text keywords."""
        timeline_facts = {
            "contract_start_date": "2027-01-22",
            "contract_end_date": "2027-04-30",
            "raw_named_phases": [
                {"phase_name": "Assessment and Implementation", "duration_weeks": 9},
                {"phase_name": "User Acceptance Testing", "duration_weeks": 3},
                {"phase_name": "Hyper-Care Support", "duration_weeks": 2},
            ]
        }
        milestones = [
            {"milestone_id": 1, "name": "Milestone 1: Implement & UAT Deployment (60%)", "planned_date": "2027-02-11"},
            {"milestone_id": 2, "name": "Milestone 2: Final Acceptance (40%)", "planned_date": "2027-04-30"},
        ]

        # "Assess - Develop Testing strategy" contains 'testing' body keyword but has 'Assess -' prefix
        # It must be classified as ASSESSMENT, not UAT
        items = [
            {
                "candidate_id": "item_01",
                "name": "Assess - Develop Testing strategy",
                "description": "Establish testing protocols and UAT entry criteria.",
                "scope_status": "IN_SCOPE",
                "work_item_eligible": True,
            },
            {
                "candidate_id": "item_02",
                "name": "Construct - Build cutover plan",
                "description": "Prepare cutover runbook for deployment.",
                "scope_status": "IN_SCOPE",
                "work_item_eligible": True,
            },
            {
                "candidate_id": "item_03",
                "name": "Go-Live - Production deployment",
                "description": "Execute cutover runbook onto production farm.",
                "scope_status": "IN_SCOPE",
                "work_item_eligible": True,
            }
        ]

        scheduled, conflicts = DeadlineInferenceService.schedule_work_items(
            in_scope_items=items,
            milestones=milestones,
            timeline_facts=timeline_facts,
        )

        sched_map = {it["candidate_id"]: it for it in scheduled}
        assert sched_map["item_01"]["phase"] == "ASSESSMENT"
        assert sched_map["item_02"]["phase"] == "BUILD"
        assert sched_map["item_03"]["phase"] == "GO_LIVE"

    def test_05_cross_module_dependency_isolation(self):
        """Verify Bug 5: CRUD and User-to-Admin dependencies do NOT link across different modules."""
        items = [
            {
                "candidate_id": "ec_01",
                "name": "Employee Collaboration - User training session",
                "module": "Employee Collaboration",
            },
            {
                "candidate_id": "ijp_01",
                "name": "Internal Job Posting - Admin view training report",
                "module": "Internal Job Posting",
            }
        ]
        linked = DeadlineInferenceService.build_work_item_dependencies(items)
        ec_item = next(it for it in linked if it["candidate_id"] == "ec_01")
        ijp_item = next(it for it in linked if it["candidate_id"] == "ijp_01")

        # Must not cross-pollute: ijp_01 must not depend on ec_01
        assert "ec_01" not in ijp_item.get("dependencies", [])
        assert "ijp_01" not in ec_item.get("dependencies", [])

    def test_06_unify_capacity_utilisation_in_detector(self):
        """Verify Bug 6: Scenario C uses 0.80 utilisation matching Scenarios A and B."""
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
                    "name": "Final Acceptance (40%)",
                    "planned_date": "2027-04-30",
                    "milestone_type": "BILLING",
                },
            ],
            "project_phases": [
                {"name": "Assessment and Implementation Phase", "duration_weeks": 9},
                {"name": "UAT Phase", "duration_weeks": 3},
                {"name": "Hyper-Care Support", "duration_weeks": 2},
            ],
            "team": {"developer_headcount": 5},
        }

        res = detect(artifact)
        assert res["has_contradiction"] is True
        scenarios = res["scenarios"]

        assert scenarios["scenario_a"]["capacity"]["utilisation"] == CAPACITY_UTILISATION
        assert scenarios["scenario_b"]["capacity"]["utilisation"] == CAPACITY_UTILISATION
        assert scenarios["scenario_c"]["capacity"]["utilisation"] == CAPACITY_UTILISATION
        assert scenarios["scenario_c"]["capacity"]["utilisation"] == 0.80
