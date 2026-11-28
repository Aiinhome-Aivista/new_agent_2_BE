from services.llm_service import LLMService
from agents.llm_schemas import StatusIngestionSchema


class StatusIngestionAgent:
    @classmethod
    def extract_status(cls, document_text: str) -> dict:
        """
        Extracts all project status updates, activities, blockers, and requests
        from MoM or status reports using LangChain token-level structured output.
        """
        from core.prompts import get_status_ingestion_prompt
        prompt = get_status_ingestion_prompt(document_text)

        try:
            structured = LLMService.generate_structured(prompt, StatusIngestionSchema)
            if isinstance(structured, StatusIngestionSchema):
                return structured.model_dump()
            if isinstance(structured, dict):
                return structured
        except Exception as e:
            print(f"[StatusIngestionAgent] generate_structured error: {e}. Falling back to generate_json.")

        return LLMService.generate_json(prompt)

