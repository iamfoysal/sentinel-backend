from .base import (
    UNEXPECTED_RESPONSE_MESSAGE,
    AICall,
    AIProviderError,
    request_json,
)

API_URL = "https://api.anthropic.com/v1/messages"
ANTHROPIC_VERSION = "2023-06-01"


async def generate(call: AICall) -> str:
    headers = {
        "x-api-key": call.api_key,
        "anthropic-version": ANTHROPIC_VERSION,
        "content-type": "application/json",
    }
    body = {
        "model": call.model,
        "max_tokens": call.max_tokens,
        "messages": [{"role": "user", "content": call.prompt}],
    }
    data = await request_json(API_URL, headers, body, call.api_key)
    try:
        return data["content"][0]["text"]
    except (KeyError, IndexError, TypeError) as exc:
        raise AIProviderError(UNEXPECTED_RESPONSE_MESSAGE) from exc
