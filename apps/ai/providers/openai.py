from .base import (
    UNEXPECTED_RESPONSE_MESSAGE,
    AICall,
    AIProviderError,
    request_json,
)

API_URL = "https://api.openai.com/v1/chat/completions"


async def generate(call: AICall) -> str:
    headers = {
        "Authorization": f"Bearer {call.api_key}",
        "content-type": "application/json",
    }
    body = {
        "model": call.model,
        "max_tokens": call.max_tokens,
        "messages": [{"role": "user", "content": call.prompt}],
    }
    data = await request_json(API_URL, headers, body, call.api_key)
    try:
        return data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        raise AIProviderError(UNEXPECTED_RESPONSE_MESSAGE) from exc
