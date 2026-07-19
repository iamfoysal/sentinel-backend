from apps.ai.constants import AIProvider

from .anthropic import generate as anthropic_generate
from .base import AICall, AIProviderError
from .gemini import generate as gemini_generate
from .openai import generate as openai_generate

__all__ = ["AICall", "AIProviderError", "PROVIDERS", "generate"]

PROVIDERS = {
    AIProvider.OPENAI: openai_generate,
    AIProvider.GEMINI: gemini_generate,
    AIProvider.ANTHROPIC: anthropic_generate,
}


async def generate(provider: int, call: AICall) -> str:
    """Provider-agnostic entry point. Calling code never branches on provider."""
    return await PROVIDERS[provider](call)
