import asyncio
import logging
import random
from dataclasses import dataclass
from typing import Any

import aiohttp
from django.conf import settings

logger = logging.getLogger(__name__)

# Longer than STRIPE_TIMEOUT (apps/stripe/client.py) -- model generation is slow,
# but still bounded so a hung provider cannot pin a worker.
AI_TIMEOUT = aiohttp.ClientTimeout(total=60, connect=10)

RETRY_STATUSES = {429, 500, 502, 503, 504}
MAX_RETRIES = 2
BASE_RETRY_DELAY = 0.5

MAX_ERROR_BODY_LEN = 500

UNREACHABLE_MESSAGE = "Sentinel could not reach the AI provider."
UNEXPECTED_RESPONSE_MESSAGE = "Unexpected response from the AI provider."


class AIProviderError(Exception):
    """User-visible provider failure. Message is already scrubbed of the API key."""


@dataclass(slots=True)
class AICall:
    api_key: str
    model: str
    prompt: str
    max_tokens: int


def scrub(text: str, api_key: str) -> str:
    """Replace any occurrence of the API key before logging or returning text."""
    text = text[:MAX_ERROR_BODY_LEN]
    if api_key:
        text = text.replace(api_key, "[redacted]")
    return text


async def request_json(
    url: str, headers: dict[str, str], body: dict[str, Any], api_key: str
) -> Any:
    """POST JSON to an AI provider, retrying transient failures with backoff.

    Mirrors the HTTP discipline of ``apps/stripe/client.py``: retry on 429/5xx
    with exponential backoff, a fresh ``ClientSession`` per attempt, and a
    per-request timeout that overrides the ``AIOHTTP_CONFIG`` session default.

    Never logs (or returns) the API key: error bodies are scrubbed first.
    """
    for attempt in range(MAX_RETRIES + 1):
        try:
            async with aiohttp.ClientSession(**settings.AIOHTTP_CONFIG) as session:
                async with session.post(
                    url, headers=headers, json=body, timeout=AI_TIMEOUT
                ) as response:
                    if response.status == 200:
                        return await response.json()

                    text = scrub(await response.text(), api_key)
                    if response.status not in RETRY_STATUSES or attempt >= MAX_RETRIES:
                        logger.warning(
                            "AI provider request failed: status=%s body=%s",
                            response.status,
                            text,
                        )
                        raise AIProviderError(text or UNREACHABLE_MESSAGE)
        except (aiohttp.ClientError, TimeoutError) as exc:
            if attempt >= MAX_RETRIES:
                logger.warning("AI provider unreachable: %s", type(exc).__name__)
                raise AIProviderError(UNREACHABLE_MESSAGE) from exc

        delay = BASE_RETRY_DELAY * (2**attempt) + random.uniform(0, BASE_RETRY_DELAY)
        await asyncio.sleep(delay)

    raise AIProviderError(UNREACHABLE_MESSAGE)
