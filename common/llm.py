"""
Tries Gemini first for screening-answer drafting; if it's out of quota,
missing, or has an invalid/placeholder API key, falls back to Groq. If both
providers are unavailable, returns [NEEDS_HUMAN_INPUT: ...] so the run keeps
going gracefully instead of crashing the job application.
"""
from . import gemini
from . import groq_llm

_FALLBACK_ERROR_HINTS = (
    "429", "quota", "rate limit", "resource_exhausted", "exhausted",
    "api_key_invalid", "api key not valid", "invalid_argument", "401", "403",
    "not set", "unauthorized", "authentication",
)


def _should_fallback(exc: Exception) -> bool:
    text = str(exc).lower()
    return any(hint in text for hint in _FALLBACK_ERROR_HINTS)


def draft_answer(question: str, profile_data: dict, job_context: str = "") -> str:
    try:
        return gemini.draft_answer(question, profile_data, job_context)
    except Exception as e:
        if not _should_fallback(e):
            raise
        print(f"  (Gemini unavailable — trying Groq fallback...)")
        try:
            return groq_llm.draft_answer(question, profile_data, job_context)
        except Exception as e2:
            print(f"  (Groq unavailable too — asking user instead: {e2})")
            return "[NEEDS_HUMAN_INPUT: AI API key not configured or invalid in .env]"
