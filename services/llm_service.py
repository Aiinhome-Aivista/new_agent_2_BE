import json
import os
import re
import time
import sys
import logging
from typing import Any, Optional
import requests
from core.config import settings

# Silence SDK AFC/internal advisory warnings
logging.getLogger("google_genai").setLevel(logging.ERROR)
logging.getLogger("google_genai.models").setLevel(logging.ERROR)

def _terminal_log(msg: str):
    """Prints verbose LLM telemetry only when VERBOSE_BACKEND_LOGS is enabled."""
    if os.getenv("VERBOSE_BACKEND_LOGS", "false").lower() not in ("true", "1", "yes"):
        return
    try:
        sys.stdout.write(msg + "\n")
        sys.stdout.flush()
    except Exception:
        print(msg, flush=True)


class LLMService:
    @classmethod
    def _get_gemini_client(cls):
        if settings.GEMINI_API_KEY:
            try:
                from google import genai
                try:
                    from google.genai.models import Models
                    Models._logged_afc_warning = True
                except Exception:
                    pass
                return genai.Client(api_key=settings.GEMINI_API_KEY)
            except ImportError:
                return None
        return None

    @classmethod
    def _call_gemini(cls, prompt: str, temperature: float = 0.2, top_k: int = None, top_p: float = None) -> str:
        client = cls._get_gemini_client()
        if not client:
            raise RuntimeError("Gemini API key is not configured or google-genai library is missing.")

        model = settings.GEMINI_MODEL or "gemini-flash-lite-latest"
        max_retries = 2
        last_error = None

        call_config = {
            "automatic_function_calling": {"disable": True},
            "temperature": temperature,
        }
        if top_k is not None:
            call_config["top_k"] = top_k
        if top_p is not None:
            call_config["top_p"] = top_p

        for attempt in range(max_retries):
            try:
                _terminal_log("=" * 75)
                _terminal_log(f"[LLM ACTIVE: GOOGLE GEMINI]")
                _terminal_log(f"  Model:     {model}")
                _terminal_log(f"  Status:    Sending request to Google Gemini API ({len(prompt)} chars)...")
                _terminal_log("=" * 75)
                t0 = time.time()
                response = client.models.generate_content(
                    model=model,
                    contents=prompt,
                    config=call_config
                )
                elapsed = time.time() - t0
                _terminal_log("-" * 75)
                _terminal_log(f"[LLM SUCCESS: GOOGLE GEMINI]")
                _terminal_log(f"  Model:     {model}")
                _terminal_log(f"  Duration:  {elapsed:.2f}s")
                if hasattr(response, 'usage_metadata') and response.usage_metadata:
                    in_tok = getattr(response.usage_metadata, 'prompt_token_count', 0) or 0
                    out_tok = getattr(response.usage_metadata, 'candidates_token_count', 0) or 0
                    tot_tok = getattr(response.usage_metadata, 'total_token_count', 0) or (in_tok + out_tok)
                    _terminal_log(f"  Tokens:    Prompt: {in_tok:,} | Completion: {out_tok:,} | Total: {tot_tok:,}")
                _terminal_log("-" * 75)
                return response.text or ""
            except Exception as e:
                last_error = e
                err_str = str(e)
                is_transient = any(k in err_str for k in ["503", "UNAVAILABLE", "high demand", "500", "INTERNAL"])
                if is_transient and attempt < max_retries - 1:
                    wait_time = 2 * (attempt + 1)
                    _terminal_log(f"[LLM RETRY] Gemini ({model}) transient spike ({err_str[:50]}). Retrying in {wait_time}s ({attempt + 1}/{max_retries})...")
                    time.sleep(wait_time)
                else:
                    break

        if last_error:
            raise last_error
        raise RuntimeError(f"Gemini model '{model}' failed.")

    @classmethod
    def resolve_ollama_base_url(cls, url_override: Optional[str] = None) -> str:
        """Resolve and normalize the Ollama HTTP base URL (e.g. http://localhost:11434)."""
        raw_url = (
            url_override
            or getattr(settings, "LLM_API_URL", "")
            or "http://localhost:11434"
        ).strip().rstrip("/")
        for suffix in ("/api/generate", "/api/chat", "/api/embed", "/api/embeddings", "/v1"):
            if raw_url.endswith(suffix):
                raw_url = raw_url[: -len(suffix)].rstrip("/")
        return raw_url or "http://localhost:11434"

    @classmethod
    def resolve_ollama_model(cls, model_name: Optional[str] = None) -> str:
        """Return explicit model override or configured LLM_MODEL."""
        return model_name or getattr(settings, "LLM_MODEL", "") or "qwen2.5:3b"

    @classmethod
    def _call_ollama(
        cls,
        prompt: str,
        temperature: float = 0.2,
        top_k: int = None,
        top_p: float = None,
        model_name: Optional[str] = None,
        base_url_override: Optional[str] = None,
        response_format: Any = None,
    ) -> str:
        """Invoke a local/remote Ollama instance via `/api/chat` (with `/api/generate` fallback)."""
        base_url = cls.resolve_ollama_base_url(base_url_override)
        model = cls.resolve_ollama_model(model_name=model_name)
        timeout = int(getattr(settings, "LLM_TIMEOUT", 300) or 300)

        options: dict = {"temperature": temperature}
        if top_k is not None:
            options["top_k"] = top_k
        if top_p is not None:
            options["top_p"] = top_p

        chat_payload: dict = {
            "model": model,
            "messages": [{"role": "user", "content": prompt}],
            "stream": False,
            "options": options,
        }
        if response_format is not None:
            chat_payload["format"] = response_format

        _terminal_log("=" * 75)
        _terminal_log(f"[LLM ACTIVE: OLLAMA] Model: {model} | Endpoint: {base_url}")
        t0 = time.time()
        resp = requests.post(f"{base_url}/api/chat", json=chat_payload, timeout=timeout)
        if resp.status_code == 404:
            gen_payload: dict = {
                "model": model,
                "prompt": prompt,
                "stream": False,
                "options": options,
            }
            if response_format is not None:
                gen_payload["format"] = response_format
            resp = requests.post(f"{base_url}/api/generate", json=gen_payload, timeout=timeout)
            resp.raise_for_status()
            data = resp.json()
            _terminal_log(f"[LLM SUCCESS: OLLAMA] Model: {model} | Duration: {time.time() - t0:.2f}s")
            return data.get("response") or ""

        resp.raise_for_status()
        data = resp.json()
        _terminal_log(f"[LLM SUCCESS: OLLAMA] Model: {model} | Duration: {time.time() - t0:.2f}s")
        msg = data.get("message") or {}
        return msg.get("content") or data.get("response") or ""

    @classmethod
    def generate(
        cls,
        prompt: str,
        temperature: float = 0.2,
        top_k: int = None,
        top_p: float = None,
        model_name: Optional[str] = None,
    ) -> str:
        """Unified LLM generation routed by LLM_PROVIDER (`gemini`, `openai`, `ollama`/`custom`)."""
        provider = str(getattr(settings, "LLM_PROVIDER", "gemini")).strip().lower()

        if provider in ("ollama", "custom", "local"):
            return cls._call_ollama(
                prompt,
                temperature=temperature,
                top_k=top_k,
                top_p=top_p,
                model_name=model_name,
            )

        if provider == "gemini" or (not provider and settings.GEMINI_API_KEY):
            try:
                return cls._call_gemini(prompt, temperature=temperature, top_k=top_k, top_p=top_p)
            except Exception as e:
                _terminal_log(f"[LLMService] Gemini direct call failed: {e}. Trying LangChain provider...")

        from services.langchain_service import LangChainService
        return LangChainService.invoke_text(prompt, temperature=temperature, model_name=model_name)

    # Convenience alias
    call = generate

    @classmethod
    def extract_json(cls, text: str) -> dict:
        """Extracts and parses JSON object or array from raw LLM output using LangChain JsonOutputParser."""
        try:
            from langchain_core.output_parsers import JsonOutputParser
            return JsonOutputParser().parse(text)
        except Exception:
            pass

        cleaned = text.strip()
        if cleaned.startswith("```"):
            cleaned = re.sub(r'^```(?:json)?\s*', '', cleaned)
            cleaned = re.sub(r'\s*```$', '', cleaned)

        try:
            return json.loads(cleaned)
        except json.JSONDecodeError:
            pass

        match = re.search(r'[\{\[].*[\}\]]', text, re.DOTALL)
        if match:
            return json.loads(match.group(0))

        raise ValueError("Could not extract valid JSON from the response text.")

    @classmethod
    def generate_json(
        cls,
        prompt: str,
        retry_count: int = 1,
        temperature: float = 0.2,
        top_k: int = None,
        top_p: float = None,
        model_name: Optional[str] = None,
    ) -> dict:
        """Generates JSON, with one retry if parsing fails."""
        provider = str(getattr(settings, "LLM_PROVIDER", "gemini")).strip().lower()
        raw_response = ""
        try:
            if provider in ("ollama", "custom", "local"):
                raw_response = cls._call_ollama(
                    prompt,
                    temperature=temperature,
                    top_k=top_k,
                    top_p=top_p,
                    model_name=model_name,
                    response_format="json",
                )
            else:
                raw_response = cls.generate(
                    prompt,
                    temperature=temperature,
                    top_k=top_k,
                    top_p=top_p,
                    model_name=model_name,
                )
            return cls.extract_json(raw_response)
        except (json.JSONDecodeError, ValueError) as e:
            if retry_count > 0:
                _terminal_log(f"[LLMService] JSON parsing failed, retrying with correction prompt. Error: {e}")
                from core.prompts import get_json_correction_prompt
                correction_prompt = get_json_correction_prompt(raw_response, str(e))
                try:
                    corrected_response = cls.generate(
                        correction_prompt,
                        temperature=temperature,
                        top_k=top_k,
                        top_p=top_p,
                        model_name=model_name,
                    )
                    return cls.extract_json(corrected_response)
                except Exception as retry_e:
                    raise RuntimeError(f"JSON correction retry failed: {retry_e}")
            raise RuntimeError(f"Failed to parse JSON from LLM: {e}")

    @classmethod
    def generate_structured(
        cls,
        prompt: str,
        schema_class,
        fallback_key: str = None,
        model_name: Optional[str] = None,
    ):
        """
        Calls the LLM and enforces output structure using schema_class.
        For Ollama/custom, uses Ollama's native JSON schema format directly before falling back.
        """
        provider = str(getattr(settings, "LLM_PROVIDER", "gemini")).strip().lower()
        if provider in ("ollama", "custom", "local"):
            try:
                raw_text = cls._call_ollama(
                    prompt,
                    temperature=0.0,
                    top_k=1,
                    top_p=1.0,
                    model_name=model_name,
                    response_format=schema_class.model_json_schema(),
                )
                return schema_class.model_validate_json(raw_text)
            except Exception as e:
                _terminal_log(f"[LLMService] Ollama schema generation failed ({e}), falling back to generate_json()")

        try:
            from services.langchain_service import LangChainService
            return LangChainService.invoke_structured(
                prompt=prompt,
                schema_class=schema_class,
                temperature=0.0,
                fallback_key=fallback_key,
                model_name=model_name,
            )
        except Exception as e:
            _terminal_log(f"[LLMService] LangChainService.invoke_structured error: {e}. Falling back to generate_json()")

        raw = cls.generate_json(prompt, temperature=0.0, top_k=1, top_p=1.0, model_name=model_name)
        if isinstance(raw, list) and fallback_key:
            raw = {fallback_key: raw}
        try:
            if isinstance(raw, dict):
                return schema_class.model_validate(raw)
            return raw
        except Exception as e:
            _terminal_log(f"[LLMService] Schema validation on fallback failed ({e}), returning raw dict")
            return raw
