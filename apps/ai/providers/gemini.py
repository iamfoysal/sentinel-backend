from .base import (
    UNEXPECTED_RESPONSE_MESSAGE,
    AICall,
    AIProviderError,
    request_json,
)

API_URL_TEMPLATE = (
    "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
)


async def generate(call: AICall) -> str:
    headers = {
        "x-goog-api-key": call.api_key,
        "content-type": "application/json",
    }
    body = {
        "contents": [{"parts": [{"text": call.prompt}]}],
        "generationConfig": {"maxOutputTokens": call.max_tokens},
    }
    url = API_URL_TEMPLATE.format(model=call.model)
    data = await request_json(url, headers, body, call.api_key)
    try:
        return data["candidates"][0]["content"]["parts"][0]["text"]
    except (KeyError, IndexError, TypeError) as exc:
        raise AIProviderError(UNEXPECTED_RESPONSE_MESSAGE) from exc
