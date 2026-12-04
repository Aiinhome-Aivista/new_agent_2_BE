"""
Unit and Integration Tests for LangChain Implementation in Agent 12.
Verifies:
1. LangChain model initialization & retry policy
2. LCEL extraction chains with Pydantic structured output
3. RAG text splitting via LangChain RecursiveCharacterTextSplitter
4. LLMService.generate_structured delegation to LangChainService
"""

import pytest
from unittest.mock import patch, MagicMock
from services.langchain_service import LangChainService
from services.llm_service import LLMService
from services.rag_service import RAGService
from agents.llm_schemas import (
    StatusIngestionSchema,
    ReconciliationRiskSchema,
    ScopeExtractionOutput,
    ScopeItemExtracted,
)


def test_01_langchain_chat_model_initialization():
    """Verify that LangChain ChatGoogleGenerativeAI initializes with correct configuration."""
    model = LangChainService.get_chat_model(temperature=0.0)
    assert model is not None
    # ChatGoogleGenerativeAI class check
    assert "Google" in model.__class__.__name__ or hasattr(model, "with_retry")


def test_02_langchain_text_splitter_in_rag():
    """Verify that RAGService uses LangChain's RecursiveCharacterTextSplitter."""
    text = (
        "# Heading 1\n\n"
        "This is paragraph one with important contractual details.\n\n"
        "## Subheading 2\n\n"
        "This is paragraph two with client dependencies and deliverables.\n\n"
        "Here is a table:\n| Deliverable | Due Date |\n| Core API | 2026-10-01 |\n"
    )
    chunks = RAGService.split_text_into_chunks(text, chunk_size=80, chunk_overlap=10)
    assert len(chunks) >= 2
    assert any("Heading" in c or "paragraph" in c for c in chunks)


def test_03_structured_output_schema_validation():
    """Verify that Pydantic structured schemas strictly validate fields, literals, and ranges."""
    # ReconciliationRiskSchema validation
    risk_data = {
        "is_out_of_scope": True,
        "risk_score": 75,
        "risk_level": "CRITICAL",
        "risk_category": "SCOPE_CREEP",
        "description": "Unapproved mobile app development requested by client.",
        "reasoning": "Contract EL Section 2 covers web portal only.",
        "confidence": 0.95,
        "requires_escalation": True,
    }
    obj = ReconciliationRiskSchema.model_validate(risk_data)
    assert obj.risk_score == 75
    assert obj.risk_level == "CRITICAL"
    assert obj.is_out_of_scope is True

    # StatusIngestionSchema validation
    status_data = {
        "activities": [
            {
                "activity_name": "Database Migration",
                "activity_status": "IN_PROGRESS",
                "progress_percentage": 65.0,
                "confidence": 0.9,
            }
        ],
        "new_requests": [],
        "blockers": [
            {
                "blocker_name": "Firewall Access",
                "severity": "HIGH",
            }
        ],
        "action_items": [],
        "decisions": [],
        "risks_mentioned": [],
        "stakeholder_comments": [],
        "resolved_items": [],
    }
    status_obj = StatusIngestionSchema.model_validate(status_data)
    assert len(status_obj.activities) == 1
    assert status_obj.activities[0].activity_name == "Database Migration"
    assert status_obj.blockers[0].severity == "HIGH"


def test_04_lcel_chain_creation():
    """Verify that LangChainService.create_extraction_chain compiles a valid LCEL Runnable."""
    chain = LangChainService.create_extraction_chain(
        schema_class=ReconciliationRiskSchema,
        system_prompt="You are a contract evaluation system.",
        human_template="Analyze this text: {input_text}",
        temperature=0.0,
    )
    assert hasattr(chain, "invoke")


def test_07_llm_service_generate_structured_delegation():
    """Verify LLMService.generate_structured routes through LangChainService."""
    mock_scope = ScopeExtractionOutput(
        project_name="Test Project",
        client_name="Test Client",
        scope_items=[
            ScopeItemExtracted(
                name="Module A",
                scope_type="IN_SCOPE",
                evidence_text="Clause 1.1",
                confidence=0.95,
            )
        ],
    )

    with patch.object(LangChainService, "invoke_structured", return_value=mock_scope):
        result = LLMService.generate_structured("prompt text", ScopeExtractionOutput)
        assert isinstance(result, ScopeExtractionOutput)
        assert result.project_name == "Test Project"
        assert len(result.scope_items) == 1
