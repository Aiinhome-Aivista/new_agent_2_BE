import requests
import json
import re
import time
import os
import sys
import logging
from core.config import settings

# Silence SDK AFC/internal advisory warnings
logging.getLogger("google_genai").setLevel(logging.ERROR)
logging.getLogger("google_genai.models").setLevel(logging.ERROR)

def _terminal_log(msg: str):
    """Prints directly to terminal with immediate flush and ASCII-safe characters."""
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
    def generate(cls, prompt: str, temperature: float = 0.2, top_k: int = None, top_p: float = None) -> str:
        """
        Unified LLM generation using Google Gemini client and LangChain provider.
        """
        provider = str(getattr(settings, "LLM_PROVIDER", "gemini")).strip().lower()

        # Priority 1: Gemini client
        if settings.GEMINI_API_KEY or provider == "gemini":
            try:
                return cls._call_gemini(prompt, temperature=temperature, top_k=top_k, top_p=top_p)
            except Exception as e:
                _terminal_log(f"[LLMService] Gemini direct call failed: {e}. Trying LangChain provider...")

        # Priority 2: Unified LangChain LCEL runner
        try:
            from services.langchain_service import LangChainService
            return LangChainService.invoke_text(prompt, temperature=temperature)
        except Exception as lc_e:
            _terminal_log(f"[LLMService] LangChain generation failed: {lc_e}")
            raise lc_e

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
    def generate_json(cls, prompt: str, retry_count: int = 1, temperature: float = 0.2, top_k: int = None, top_p: float = None) -> dict:
        """Generates JSON, with one retry if parsing fails."""
        try:
            raw_response = cls.generate(prompt, temperature=temperature, top_k=top_k, top_p=top_p)
            return cls.extract_json(raw_response)
        except (json.JSONDecodeError, ValueError) as e:
            if retry_count > 0:
                print(f"[LLMService] JSON parsing failed, retrying with correction prompt. Error: {e}")
                from core.prompts import get_json_correction_prompt
                correction_prompt = get_json_correction_prompt(raw_response, str(e))
                try:
                    corrected_response = cls.generate(correction_prompt, temperature=temperature, top_k=top_k, top_p=top_p)
                    return cls.extract_json(corrected_response)
                except Exception as retry_e:
                    raise RuntimeError(f"JSON correction retry failed: {retry_e}")
            raise RuntimeError(f"Failed to parse JSON from LLM: {e}")

    @classmethod
    def generate_structured(cls, prompt: str, schema_class, fallback_key: str = None):
        """
        Calls the LLM and enforces output structure at the token level using
        LangChain structured output and a Pydantic BaseModel schema.
        Eliminates all json.loads() failures for structured JSON extraction calls.

        Args:
            prompt: The prompt string to send to the LLM.
            schema_class: A pydantic BaseModel subclass from agents/llm_schemas.py.
            fallback_key: If the schema wraps items in a dict key (e.g. 'items'),
                          pass that key to extract the list when falling back to
                          generate_json().

        Returns:
            An instance of schema_class on success, or falls back to generate_json()
            result if structured output is unavailable.
        """
        try:
            from services.langchain_service import LangChainService
            return LangChainService.invoke_structured(
                prompt=prompt,
                schema_class=schema_class,
                temperature=0.0,
                fallback_key=fallback_key,
            )
        except Exception as e:
            print(f"[LLMService] LangChainService.invoke_structured error: {e}. Falling back to generate_json()")

        # Fallback: regular JSON generation + manual parsing with deterministic extraction parameters
        raw = cls.generate_json(prompt, temperature=0.0, top_k=1, top_p=1.0)
        # If raw is a list (some prompts return a list at top level), wrap it
        if isinstance(raw, list) and fallback_key:
            raw = {fallback_key: raw}
        try:
            if isinstance(raw, dict):
                return schema_class.model_validate(raw)
            return raw
        except Exception as e:
            print(f"[LLMService] Schema validation on fallback failed ({e}), returning raw dict")
            return raw
