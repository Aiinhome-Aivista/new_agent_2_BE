import os
import re
import threading
from typing import List, Dict, Any, Optional
from core.config import settings
from .base import BaseVectorStoreProvider


DEFAULT_CHROMA_MODEL_KEY = "huggingface:sentence-transformers/all-MiniLM-L6-v2"


class ChromaVectorStoreProvider(BaseVectorStoreProvider):
    """
    Local ChromaDB Vector Database Provider.
    Operates in embedded persistent mode on local disk.
    Scopes collections per embedding model so switching vector dimensions does not conflict.
    """

    def __init__(self):
        self._client = None
        self._collections: Dict[str, Any] = {}
        self._lock = threading.RLock()

    @classmethod
    def get_collection_name_for_active_model(cls) -> str:
        from services.embedding_service import EmbeddingService
        model_key = EmbeddingService.get_active_model_key()
        if model_key == DEFAULT_CHROMA_MODEL_KEY:
            return "acse_documents"
        slug = re.sub(r"[^a-zA-Z0-9._-]+", "_", model_key).strip("._-")
        # Chroma collection names require 3-63 chars starting & ending with alphanumeric
        name = f"acse_docs_{slug}"[:63].rstrip("._-")
        if len(name) < 3:
            name = "acse_documents"
        return name

    def get_client(self):
        if self._client is None:
            with self._lock:
                if self._client is None:
                    import chromadb
                    from chromadb.config import Settings as ChromaSettings
                    db_path = os.path.abspath(settings.CHROMA_PATH)
                    os.makedirs(db_path, exist_ok=True)
                    self._client = chromadb.PersistentClient(
                        path=db_path,
                        settings=ChromaSettings(anonymized_telemetry=False)
                    )
        return self._client

    def get_collection(self):
        target_name = self.get_collection_name_for_active_model()
        if target_name not in self._collections:
            with self._lock:
                if target_name not in self._collections:
                    client = self.get_client()
                    self._collections[target_name] = client.get_or_create_collection(name=target_name)
        return self._collections[target_name]

    def add_chunks(
        self,
        project_id: int,
        document_id: int,
        document_name: str,
        document_type: str,
        chunks: List[Dict[str, Any]],
        embeddings: List[List[float]],
    ) -> None:
        collection = self.get_collection()
        ids = []
        metadatas = []
        documents = []

        for chunk in chunks:
            chunk_id = f"proj_{project_id}_doc_{document_id}_chunk_{chunk['chunk_index']}"
            ids.append(chunk_id)
            documents.append(chunk["text"])
            metadatas.append({
                "project_id": project_id,
                "document_id": document_id,
                "document_name": document_name,
                "document_type": document_type,
                "page_number": chunk.get("page_number", -1) or -1,
                "chunk_index": chunk["chunk_index"],
            })

        if ids:
            collection.add(
                ids=ids,
                embeddings=embeddings,
                metadatas=metadatas,
                documents=documents,
            )

    def search(
        self,
        project_id: int,
        query_embedding: List[float],
        document_types: Optional[List[str]] = None,
        top_k: int = 10,
    ) -> Dict[str, Any]:
        collection = self.get_collection()
        where_filter = None
        if document_types:
            if len(document_types) == 1:
                where_filter = {"$and": [{"project_id": project_id}, {"document_type": document_types[0]}]}
            else:
                where_filter = {"$and": [{"project_id": project_id}, {"document_type": {"$in": document_types}}]}
        else:
            where_filter = {"project_id": project_id}

        results = collection.query(
            query_embeddings=[query_embedding],
            n_results=top_k,
            where=where_filter,
            include=["documents", "metadatas", "distances"],
        )
        return results

    def delete_document_chunks(self, document_id: int) -> None:
        client = self.get_client()
        try:
            collections = client.list_collections()
        except Exception:
            collections = [self.get_collection()]
        for coll in collections:
            try:
                target = client.get_collection(coll.name) if hasattr(coll, "name") else coll
                target.delete(where={"document_id": document_id})
            except Exception:
                pass

    def probe_document(self, project_id: int, document_id: int) -> Dict[str, Any]:
        collection = self.get_collection()
        doc_filter = {
            "$and": [
                {"project_id": {"$eq": project_id}},
                {"document_id": {"$eq": document_id}},
            ]
        }
        res = collection.get(where=doc_filter, limit=5, include=["metadatas"])
        ids = res.get("ids") or []
        return {"ids": ids, "count": len(ids)}

