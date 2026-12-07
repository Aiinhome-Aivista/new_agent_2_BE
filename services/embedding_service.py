from typing import Dict, List
import requests
from core.config import settings


_OLLAMA_EMBED_HINTS = ("nomic-embed", "qwen3-embedding", "mxbai-embed", "bge-", "snowflake-arctic-embed")


class EmbeddingService:
    _models: Dict[str, object] = {}
    _dimensions: Dict[str, int] = {}

    @classmethod
    def _is_auto_ollama_model(cls, model_val: str) -> bool:
        lower_m = (model_val or "").strip().lower()
        return bool(lower_m) and (
            (":" in lower_m and "/" not in lower_m) or any(h in lower_m for h in _OLLAMA_EMBED_HINTS)
        )

    @classmethod
    def get_active_provider(cls) -> str:
        provider = str(getattr(settings, "EMBEDDING_PROVIDER", "huggingface") or "huggingface").strip().lower()
        model_val = str(getattr(settings, "EMBEDDING_MODEL", "") or "").strip()
        if provider in ("huggingface", "hf", "sentence_transformers", "default"):
            if cls._is_auto_ollama_model(model_val):
                return "ollama"
            return "huggingface"
        if provider in ("gemini", "google", "google_genai"):
            return "gemini"
        return provider

    @classmethod
    def get_active_model(cls) -> str:
        explicit_provider = str(getattr(settings, "EMBEDDING_PROVIDER", "huggingface") or "huggingface").strip().lower()
        emb_model = str(getattr(settings, "EMBEDDING_MODEL", "") or "").strip()
        ollama_model = str(getattr(settings, "OLLAMA_EMBEDDING_MODEL", "") or "").strip()

        if explicit_provider == "ollama":
            if ollama_model:
                return ollama_model
            if emb_model and "/" not in emb_model:
                return emb_model
            return "nomic-embed-text"

        if explicit_provider in ("gemini", "google", "google_genai"):
            return str(getattr(settings, "GEMINI_EMBEDDING_MODEL", "") or "gemini-embedding-001").strip()

        if explicit_provider == "openai":
            return str(getattr(settings, "OPENAI_EMBEDDING_MODEL", "") or "text-embedding-3-small").strip()

        if cls._is_auto_ollama_model(emb_model):
            return emb_model

        return emb_model or "sentence-transformers/all-MiniLM-L6-v2"

    @classmethod
    def get_active_model_key(cls) -> str:
        return f"{cls.get_active_provider()}:{cls.get_active_model()}"

    @classmethod
    def get_model(cls):
        if cls.get_active_provider() != "huggingface":
            return None
        model_name = cls.get_active_model()
        if model_name not in cls._models:
            from sentence_transformers import SentenceTransformer
            cls._models[model_name] = SentenceTransformer(model_name, device="cpu")
        return cls._models[model_name]

    @classmethod
    def _encode_ollama_batch(cls, texts: List[str], model_name: str) -> List[List[float]]:
        if not texts:
            return []
        from services.llm_service import LLMService
        base_url = LLMService.resolve_ollama_base_url()
        timeout = int(getattr(settings, "LLM_TIMEOUT", 300) or 300)

        resp = requests.post(
            f"{base_url}/api/embed",
            json={"model": model_name, "input": texts},
            timeout=timeout,
        )
        if resp.status_code != 404:
            resp.raise_for_status()
            data = resp.json()
            embs = data.get("embeddings")
            if embs and len(embs) == len(texts):
                return embs

        # Legacy Ollama /api/embeddings fallback (single prompt per request)
        vectors: List[List[float]] = []
        for t in texts:
            r = requests.post(
                f"{base_url}/api/embeddings",
                json={"model": model_name, "prompt": t},
                timeout=timeout,
            )
            r.raise_for_status()
            d = r.json()
            vec = d.get("embedding")
            if not vec:
                raise RuntimeError(f"Ollama returned empty embedding for model '{model_name}'")
            vectors.append(vec)
        return vectors

    @classmethod
    def _encode_gemini_batch(cls, texts: List[str], model_name: str) -> List[List[float]]:
        if not texts:
            return []
        api_key = (
            getattr(settings, "GEMINI_EMBEDDING_API_KEY", "")
            or getattr(settings, "GEMINI_API_KEY", "")
        ).strip()
        if not api_key:
            raise RuntimeError("Gemini embedding key missing: set GEMINI_API_KEY or GEMINI_EMBEDDING_API_KEY.")

        from google import genai
        client = genai.Client(api_key=api_key)
        vectors: List[List[float]] = []
        batch_size = 100
        for i in range(0, len(texts), batch_size):
            batch = texts[i : i + batch_size]
            resp = client.models.embed_content(model=model_name, contents=batch)
            embs = getattr(resp, "embeddings", None) or []
            for e in embs:
                vectors.append(list(e.values))
        if len(vectors) != len(texts):
            raise RuntimeError(f"Gemini embeddings count mismatch: expected {len(texts)}, got {len(vectors)}")
        return vectors

    @classmethod
    def _encode_openai_batch(cls, texts: List[str], model_name: str) -> List[List[float]]:
        if not texts:
            return []
        api_key = (
            getattr(settings, "OPENAI_EMBEDDING_API_KEY", "")
            or getattr(settings, "OPENAI_API_KEY", "")
        ).strip()
        if not api_key:
            raise RuntimeError("OpenAI embedding key missing: set OPENAI_API_KEY or OPENAI_EMBEDDING_API_KEY.")

        from openai import OpenAI
        base_url = str(getattr(settings, "OPENAI_BASE_URL", "") or "").strip() or None
        client = OpenAI(api_key=api_key, base_url=base_url)
        vectors: List[List[float]] = []
        batch_size = 500
        for i in range(0, len(texts), batch_size):
            batch = texts[i : i + batch_size]
            resp = client.embeddings.create(model=model_name, input=batch)
            for item in resp.data:
                vectors.append(list(item.embedding))
        return vectors

    @classmethod
    def encode(cls, text: str) -> List[float]:
        return cls.encode_batch([text])[0]

    @classmethod
    def get_embedding(cls, text: str) -> List[float]:
        """Backward-compatible alias for encode."""
        return cls.encode(text)

    @classmethod
    def encode_batch(cls, texts: List[str]) -> List[List[float]]:
        if not texts:
            return []
        provider = cls.get_active_provider()
        model_name = cls.get_active_model()
        if provider == "ollama":
            return cls._encode_ollama_batch(texts, model_name)
        if provider == "gemini":
            return cls._encode_gemini_batch(texts, model_name)
        if provider == "openai":
            return cls._encode_openai_batch(texts, model_name)
        model = cls.get_model()
        return model.encode(texts).tolist()

    @classmethod
    def get_dimension(cls) -> int:
        """Returns the output vector dimension for the configured embedding model."""
        key = cls.get_active_model_key()
        if key in cls._dimensions:
            return cls._dimensions[key]
        if cls.get_active_provider() != "huggingface":
            dim = len(cls.encode("dimension probe"))
        else:
            dim = int(cls.get_model().get_sentence_embedding_dimension())
        cls._dimensions[key] = dim
        return dim
