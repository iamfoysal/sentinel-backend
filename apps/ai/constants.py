from django.db import models


class AIProvider(models.IntegerChoices):
    OPENAI = 1, "OpenAI"
    GEMINI = 2, "Google Gemini"
    ANTHROPIC = 3, "Anthropic Claude"


DEFAULT_MODELS: dict[int, str] = {
    AIProvider.OPENAI: "gpt-4o-mini",
    AIProvider.GEMINI: "gemini-2.0-flash",
    AIProvider.ANTHROPIC: "claude-opus-4-8",
}

# Prompt/response bounds (mirrors process_event.py caps discipline)
MAX_FRAMES = 15
MAX_BREADCRUMBS = 20
MAX_FIELD_LEN = 500  # title / culprit / exception value
MAX_FRAME_FIELD_LEN = 200  # filename / function / module
MAX_PROMPT_CHARS = 12_000  # hard ceiling, truncated tail-first
MAX_RESPONSE_TOKENS = 1024
