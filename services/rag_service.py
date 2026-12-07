from typing import List, Dict, Any, Optional
from services.embedding_service import EmbeddingService
from services.chroma_service import ChromaService
from services.bm25_service import BM25Service
from services.hybrid_retrieval_service import HybridRetrievalService
from core.config import settings

class RAGService:
    _text_splitter = None

    @classmethod
    def get_text_splitter(cls, chunk_size: Optional[int] = None, chunk_overlap: Optional[int] = None):
        """Returns a configured LangChain RecursiveCharacterTextSplitter."""
        from langchain_text_splitters import RecursiveCharacterTextSplitter
        size = chunk_size or getattr(settings, "CHUNK_SIZE", 1000)
        overlap = chunk_overlap or getattr(settings, "CHUNK_OVERLAP", 200)
        return RecursiveCharacterTextSplitter(
            chunk_size=size,
            chunk_overlap=overlap,
            separators=["\n\n", "\n", ". ", " ", ""]
        )

    @classmethod
    def split_text_into_chunks(cls, text: str, chunk_size: Optional[int] = None, chunk_overlap: Optional[int] = None) -> List[str]:
        """Splits raw document text into semantic chunks using LLM chunking (if enabled) or LangChain text splitters."""
        if getattr(settings, "ENABLE_LLM_CHUNKING", False) and chunk_size is None and chunk_overlap is None:
            from services.document_service import DocumentService
            return DocumentService.chunk_with_llm(text)
        splitter = cls.get_text_splitter(chunk_size=chunk_size, chunk_overlap=chunk_overlap)
        return splitter.split_text(text)

    @staticmethod
    def index_document(project_id: int, document_id: int, document_name: str, document_type: str, chunks: list[dict]):

        if not chunks:
            return

        # 1. Embed text
        texts = [c["text"] for c in chunks]
        embeddings = EmbeddingService.encode_batch(texts)
        
        # 2. Add to Chroma
        ChromaService.add_chunks(project_id, document_id, document_name, document_type, chunks, embeddings)
        
        # 3. Add to BM25
        BM25Service.add_chunks(project_id, document_id, document_name, document_type, chunks)

    @staticmethod
    def retrieve_evidence(project_id: int, query: str, document_types: list[str] = None):
        return HybridRetrievalService.retrieve(project_id, query, document_types)

    @staticmethod
    def delete_document(project_id: int, document_id: int):
        ChromaService.delete_document_chunks(document_id)
        BM25Service.delete_document_chunks(project_id, document_id)
