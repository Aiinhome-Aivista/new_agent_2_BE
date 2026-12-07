"""
LangChain Service — services/langchain_service.py

Unified, industry-standard LangChain abstraction layer for Agent 12 (ACSE).
Provides:
1. Dynamic Chat Model initialization (Gemini, with OpenAI/fallback support)
2. Token-level Pydantic Structured Output chains (eliminating regex JSON parsing)
3. ChatPromptTemplate LCEL chaining (system/human message role segregation)
4. Built-in exponential backoff retries (.with_retry)
5. Zero-regression compatibility for all existing agents and services
"""

import os
from typing import Type, TypeVar, Optional, Any, Dict, List
import logging
from pydantic import BaseModel
from core.config import settings

logger = logging.getLogger(__name__)

T = TypeVar("T", bound=BaseModel)


class LangChainService:
    _cached_models: Dict[str, Any] = {}
    _langsmith_initialized: bool = False

    @classmethod
    def setup_langsmith_tracing(cls) -> bool:
        """
        Configures environment variables for native LangSmith tracing across
        all LangChain LCEL chains and LangGraph workflows.
        Activates when LANGCHAIN_TRACING_V2 is enabled or an API key is present.
        """
        tracing_enabled = (
            os.getenv("LANGCHAIN_TRACING_V2", "").lower() in ("true", "1")
            or getattr(settings, "LANGCHAIN_TRACING_V2", False)
            or bool(os.getenv("LANGCHAIN_API_KEY", "") or getattr(settings, "LANGCHAIN_API_KEY", ""))
        )
        if tracing_enabled:
            os.environ["LANGCHAIN_TRACING_V2"] = "true"
            endpoint = os.getenv("LANGCHAIN_ENDPOINT") or getattr(settings, "LANGCHAIN_ENDPOINT", "https://api.smith.langchain.com") or "https://api.smith.langchain.com"
            os.environ["LANGCHAIN_ENDPOINT"] = endpoint
            project = os.getenv("LANGCHAIN_PROJECT") or getattr(settings, "LANGCHAIN_PROJECT", "Agent-12") or "Agent-12"
            os.environ["LANGCHAIN_PROJECT"] = project
            api_key = os.getenv("LANGCHAIN_API_KEY") or getattr(settings, "LANGCHAIN_API_KEY", "")
            if api_key:
                os.environ["LANGCHAIN_API_KEY"] = api_key
            if not cls._langsmith_initialized:
                logger.info(f"[LangSmith] Native tracing active -> Project: {project}, Endpoint: {endpoint}")
                cls._langsmith_initialized = True
            return True
        return False

    @classmethod
    def get_chat_model(
        cls,
        model_name: Optional[str] = None,
        temperature: float = 0.0,
    ) -> Any:
        """
        Returns a configured LangChain ChatModel instance routed by settings.LLM_PROVIDER.
        Supports Google Gemini, OpenAI, and Ollama / OpenAI-compatible local models.
        """
        cls.setup_langsmith_tracing()
        provider = str(getattr(settings, "LLM_PROVIDER", "gemini")).strip().lower()

        if provider in ("ollama", "custom", "local"):
            from services.llm_service import LLMService
            base_url = LLMService.resolve_ollama_base_url()
            effective_model = LLMService.resolve_ollama_model(model_name=model_name)
            cache_key = f"{provider}:{base_url}:{effective_model}:{temperature}"
            if cache_key in cls._cached_models:
                return cls._cached_models[cache_key]
            try:
                import importlib
                openai_mod = importlib.import_module("langchain_openai")
                ChatOpenAI = getattr(openai_mod, "ChatOpenAI")
                model = ChatOpenAI(
                    model=effective_model,
                    temperature=temperature,
                    api_key="ollama",
                    base_url=f"{base_url}/v1",
                    timeout=int(getattr(settings, "LLM_TIMEOUT", 300) or 300),
                )
                cls._cached_models[cache_key] = model
                return model
            except Exception as e:
                logger.warning(f"[LangChainService] Failed to initialize Ollama ChatOpenAI ({effective_model}): {e}")

        effective_model = model_name or settings.GEMINI_MODEL or "gemini-flash-lite-latest"
        cache_key = f"{provider}:{effective_model}:{temperature}"

        if cache_key in cls._cached_models:
            return cls._cached_models[cache_key]

        model = None
        if provider == "openai" and settings.OPENAI_API_KEY:
            try:
                import importlib
                openai_mod = importlib.import_module("langchain_openai")
                ChatOpenAI = getattr(openai_mod, "ChatOpenAI")
                model = ChatOpenAI(
                    model=model_name or settings.OPENAI_MODEL or "gpt-4o-mini",
                    temperature=temperature,
                    api_key=settings.OPENAI_API_KEY,
                    base_url=settings.OPENAI_BASE_URL or None,
                )
            except Exception as e:
                logger.warning(f"[LangChainService] Failed to initialize ChatOpenAI: {e}")

        if model is None and (provider == "gemini" or settings.GEMINI_API_KEY) and settings.GEMINI_API_KEY:
            try:
                from langchain_google_genai import ChatGoogleGenerativeAI
                model = ChatGoogleGenerativeAI(
                    model=effective_model,
                    temperature=temperature,
                    top_k=1 if temperature == 0.0 else None,
                    top_p=1.0 if temperature == 0.0 else None,
                    google_api_key=settings.GEMINI_API_KEY,
                )
            except Exception as e:
                logger.warning(f"[LangChainService] Failed to initialize ChatGoogleGenerativeAI: {e}")

        if model is None and settings.OPENAI_API_KEY:
            try:
                import importlib
                openai_mod = importlib.import_module("langchain_openai")
                ChatOpenAI = getattr(openai_mod, "ChatOpenAI")
                model = ChatOpenAI(
                    model=settings.OPENAI_MODEL or "gpt-4o-mini",
                    temperature=temperature,
                    api_key=settings.OPENAI_API_KEY,
                    base_url=settings.OPENAI_BASE_URL or None,
                )
            except Exception as e:
                logger.warning(f"[LangChainService] Failed to initialize ChatOpenAI fallback: {e}")

        if model is not None:
            cls._cached_models[cache_key] = model
            return model

        raise RuntimeError(
            "LangChain ChatModel could not be initialized. Configure GEMINI_API_KEY, OPENAI_API_KEY, or LLM_PROVIDER=ollama."
        )

    @classmethod
    def create_extraction_chain(
        cls,
        schema_class: Type[T],
        system_prompt: Optional[str] = None,
        human_template: str = "{input_text}",
        temperature: float = 0.0,
        max_retries: int = 3,
    ) -> Any:
        """
        Creates a composable LCEL structured extraction chain:
        ChatPromptTemplate -> ChatModel.with_structured_output(schema_class)
        """
        from langchain_core.prompts import ChatPromptTemplate

        messages = []
        if system_prompt:
            messages.append(("system", system_prompt))
        messages.append(("human", human_template))

        prompt = ChatPromptTemplate.from_messages(messages)
        model = cls.get_chat_model(temperature=temperature)
        structured_model = model.with_structured_output(schema_class)
        if max_retries > 1:
            try:
                structured_model = structured_model.with_retry(
                    stop_after_attempt=max_retries,
                    wait_exponential_jitter=True,
                )
            except Exception:
                pass

        return prompt | structured_model

    @classmethod
    def invoke_structured(
        cls,
        prompt: str,
        schema_class: Type[T],
        system_prompt: Optional[str] = None,
        temperature: float = 0.0,
        fallback_key: Optional[str] = None,
        model_name: Optional[str] = None,
    ) -> T:
        """
        Executes structured extraction using LangChain with token-level schema enforcement.
        Falls back to LLMService.generate_json() if LangChain is unavailable or fails.
        """
        try:
            model = cls.get_chat_model(model_name=model_name, temperature=temperature)
            structured_model = model.with_structured_output(schema_class)

            if system_prompt:
                from langchain_core.prompts import ChatPromptTemplate
                chain = ChatPromptTemplate.from_messages([
                    ("system", system_prompt),
                    ("human", "{user_prompt}")
                ]) | structured_model
                result = chain.invoke({"user_prompt": prompt})
            else:
                result = structured_model.invoke(prompt)

            if isinstance(result, schema_class):
                return result
            if isinstance(result, dict):
                return schema_class.model_validate(result)
            return result
        except Exception as e:
            logger.warning(
                f"[LangChainService] invoke_structured failed with ({e}), falling back to generate_json"
            )
            from services.llm_service import LLMService
            raw = LLMService.generate_json(prompt, temperature=temperature, model_name=model_name)
            if isinstance(raw, list) and fallback_key:
                raw = {fallback_key: raw}
            if isinstance(raw, dict):
                return schema_class.model_validate(raw)
            return raw

    @classmethod
    def invoke_text(
        cls,
        prompt: str,
        system_prompt: Optional[str] = None,
        temperature: float = 0.2,
        model_name: Optional[str] = None,
    ) -> str:
        """
        Executes text generation using LangChain LCEL:
        ChatPromptTemplate | ChatModel | StrOutputParser()
        """
        try:
            from langchain_core.output_parsers import StrOutputParser
            from langchain_core.prompts import ChatPromptTemplate

            messages = []
            if system_prompt:
                messages.append(("system", system_prompt))
            messages.append(("human", "{user_prompt}"))

            chain = (
                ChatPromptTemplate.from_messages(messages)
                | cls.get_chat_model(model_name=model_name, temperature=temperature)
                | StrOutputParser()
            )
            return chain.invoke({"user_prompt": prompt})
        except Exception as e:
            logger.warning(f"[LangChainService] invoke_text failed ({e}), falling back to LLMService.generate")
            from services.llm_service import LLMService
            return LLMService.generate(prompt, temperature=temperature, model_name=model_name)
