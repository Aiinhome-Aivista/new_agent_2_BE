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


def test_08_ollama_multi_model_routing_embeddings_and_chroma_scoping():
    """Verify Ollama LLM_API_URL/LLM_MODEL, separate CHUNKING_MODEL, Ollama embeddings, and Chroma/Azure scoping."""
    from core.config import settings
    from services.embedding_service import EmbeddingService
    from services.vector_store.chroma_provider import ChromaVectorStoreProvider
    from services.vector_store.azure_search_provider import AzureVectorSearchProvider
    from services.document_service import DocumentService

    # Default collection stays backward-compatible for all-MiniLM-L6-v2
    with patch.object(settings, "EMBEDDING_PROVIDER", "huggingface"), \
         patch.object(settings, "EMBEDDING_MODEL", "sentence-transformers/all-MiniLM-L6-v2"):
        assert EmbeddingService.get_active_provider() == "huggingface"
        assert EmbeddingService.get_active_model() == "sentence-transformers/all-MiniLM-L6-v2"
        assert ChromaVectorStoreProvider.get_collection_name_for_active_model() == "acse_documents"

    # Switching to Ollama embedding models isolates Chroma collections by model
    with patch.object(settings, "EMBEDDING_PROVIDER", "ollama"), \
         patch.object(settings, "OLLAMA_EMBEDDING_MODEL", "nomic-embed-text"):
        assert EmbeddingService.get_active_provider() == "ollama"
        assert EmbeddingService.get_active_model() == "nomic-embed-text"
        col_nomic = ChromaVectorStoreProvider.get_collection_name_for_active_model()
        assert col_nomic == "acse_docs_ollama_nomic-embed-text"

    with patch.object(settings, "EMBEDDING_PROVIDER", "ollama"), \
         patch.object(settings, "OLLAMA_EMBEDDING_MODEL", "qwen3-embedding:0.6b"):
        col_qwen = ChromaVectorStoreProvider.get_collection_name_for_active_model()
        assert col_qwen == "acse_docs_ollama_qwen3-embedding_0.6b"
        assert col_qwen != col_nomic
        assert col_qwen != "acse_documents"

    # Single LLM_API_URL + LLM_MODEL handles Ollama calls cleanly even when GEMINI_API_KEY is present
    fake_resp = MagicMock()
    fake_resp.status_code = 200
    fake_resp.json.return_value = {"message": {"content": "Grounded Ollama answer"}}
    fake_resp.raise_for_status.return_value = None

    with patch.object(settings, "LLM_PROVIDER", "ollama"), \
         patch.object(settings, "GEMINI_API_KEY", "dummy-key"), \
         patch.object(settings, "LLM_API_URL", "http://localhost:11434"), \
         patch.object(settings, "LLM_MODEL", "mistral-small:24b"), \
         patch("services.llm_service.requests.post", return_value=fake_resp) as mock_post:
        assert LLMService.resolve_ollama_model() == "mistral-small:24b"
        ans = LLMService.generate("Summarize milestone")
        assert ans == "Grounded Ollama answer"
        assert mock_post.call_args.kwargs["json"]["model"] == "mistral-small:24b"
        assert mock_post.call_args.args[0] == "http://localhost:11434/api/chat"

    # Ollama batch embeddings reuse LLM_API_URL /api/embed
    embed_resp = MagicMock()
    embed_resp.status_code = 200
    embed_resp.json.return_value = {"embeddings": [[0.1, 0.2, 0.3], [0.4, 0.5, 0.6]]}
    embed_resp.raise_for_status.return_value = None

    with patch.object(settings, "EMBEDDING_PROVIDER", "ollama"), \
         patch.object(settings, "OLLAMA_EMBEDDING_MODEL", "nomic-embed-text"), \
         patch.object(settings, "LLM_API_URL", "http://localhost:11434"), \
         patch("services.embedding_service.requests.post", return_value=embed_resp) as mock_emb_post:
        vecs = EmbeddingService.encode_batch(["hello", "world"])
        assert vecs == [[0.1, 0.2, 0.3], [0.4, 0.5, 0.6]]
        assert mock_emb_post.call_args.kwargs["json"]["model"] == "nomic-embed-text"
        assert mock_emb_post.call_args.args[0] == "http://localhost:11434/api/embed"

    # Independent CHUNKING_MODEL (qwen2.5:1.5b) works even when main LLM is mistral or gemini
    chunk_resp = MagicMock()
    chunk_resp.status_code = 200
    chunk_resp.json.return_value = {"message": {"content": '{"chunks": ["Chunk A", "Chunk B"]}'}}
    chunk_resp.raise_for_status.return_value = None

    long_text = ("Section 1 Scope: Deliver REST APIs and dashboard UI. " * 40).strip()
    with patch.object(settings, "ENABLE_LLM_CHUNKING", True), \
         patch.object(settings, "LLM_PROVIDER", "gemini"), \
         patch.object(settings, "CHUNKING_API_URL", "http://localhost:11434"), \
         patch.object(settings, "CHUNKING_MODEL", "qwen2.5:1.5b"), \
         patch("services.llm_service.requests.post", return_value=chunk_resp) as mock_chunk_post:
        chunks = DocumentService.chunk_with_llm(long_text)
        assert chunks == ["Chunk A", "Chunk B"]
        assert mock_chunk_post.call_args.kwargs["json"]["model"] == "qwen2.5:1.5b"

    # Azure collection adapter supports both .get() and .query() (needed by DeepScanExtractor)
    az = AzureVectorSearchProvider()
    with patch.object(az, "search", return_value={
        "documents": [["doc1 text", "doc2 text"]],
        "metadatas": [[{"project_id": 1, "document_id": 10}, {"project_id": 1, "document_id": 99}]],
        "distances": [[0.1, 0.2]],
        "ids": [["id1", "id2"]],
    }):
        qres = az.get_collection().query(
            query_embeddings=[[0.1] * 384],
            n_results=5,
            where={"$and": [{"project_id": {"$eq": 1}}, {"document_id": {"$eq": 10}}]},
        )
        assert qres["ids"] == [["id1"]]


def test_09_gemini_and_openai_embeddings_and_chroma_scoping():
    """Verify EMBEDDING_PROVIDER=gemini and EMBEDDING_PROVIDER=openai route via SDK and isolate Chroma collections."""
    from core.config import settings
    from services.embedding_service import EmbeddingService
    from services.vector_store.chroma_provider import ChromaVectorStoreProvider

    fake_emb = MagicMock()
    fake_emb.values = [0.25, 0.75]
    fake_gemini_resp = MagicMock()
    fake_gemini_resp.embeddings = [fake_emb]
    fake_gemini_client = MagicMock()
    fake_gemini_client.models.embed_content.return_value = fake_gemini_resp

    with patch.object(settings, "EMBEDDING_PROVIDER", "gemini"), \
         patch.object(settings, "GEMINI_EMBEDDING_MODEL", "gemini-embedding-001"), \
         patch.object(settings, "GEMINI_EMBEDDING_API_KEY", ""), \
         patch.object(settings, "GEMINI_API_KEY", "test-gem-key"), \
         patch("google.genai.Client", return_value=fake_gemini_client) as mock_genai:
        assert EmbeddingService.get_active_provider() == "gemini"
        assert EmbeddingService.get_active_model() == "gemini-embedding-001"
        assert ChromaVectorStoreProvider.get_collection_name_for_active_model() == "acse_docs_gemini_gemini-embedding-001"
        vec = EmbeddingService.encode("contract milestone")
        assert vec == [0.25, 0.75]
        assert mock_genai.call_args.kwargs["api_key"] == "test-gem-key"
        assert fake_gemini_client.models.embed_content.call_args.kwargs["model"] == "gemini-embedding-001"

    fake_openai_item = MagicMock()
    fake_openai_item.embedding = [0.1, 0.2, 0.9]
    fake_openai_resp = MagicMock()
    fake_openai_resp.data = [fake_openai_item]
    fake_openai_client = MagicMock()
    fake_openai_client.embeddings.create.return_value = fake_openai_resp

    with patch.object(settings, "EMBEDDING_PROVIDER", "openai"), \
         patch.object(settings, "OPENAI_EMBEDDING_MODEL", "text-embedding-3-small"), \
         patch.object(settings, "OPENAI_EMBEDDING_API_KEY", "emb-override-key"), \
         patch("openai.OpenAI", return_value=fake_openai_client) as mock_oai:
        assert EmbeddingService.get_active_provider() == "openai"
        assert EmbeddingService.get_active_model() == "text-embedding-3-small"
        assert ChromaVectorStoreProvider.get_collection_name_for_active_model() == "acse_docs_openai_text-embedding-3-small"
        vec = EmbeddingService.encode("scope deliverable")
        assert vec == [0.1, 0.2, 0.9]
        assert mock_oai.call_args.kwargs["api_key"] == "emb-override-key"
        assert fake_openai_client.embeddings.create.call_args.kwargs["model"] == "text-embedding-3-small"
