"""Shared OpenRouter chat-completion client.

The model comes from OPENROUTER_MODEL (default DEFAULT_MODEL). Non-2xx replies
raise OpenRouterError carrying OpenRouter's own error message; the key and
headers are never logged.
"""

import logging
import os

import httpx

OPENROUTER_BASE = "https://openrouter.ai/api/v1"
DEFAULT_MODEL = "google/gemini-3.8-flash"

logger = logging.getLogger("uvicorn.error")


def model() -> str:
    return os.getenv("OPENROUTER_MODEL") or DEFAULT_MODEL


class OpenRouterError(Exception):
    def __init__(self, message: str, status_code: int | None = None):
        self.message = message
        self.status_code = status_code
        super().__init__(f"The AI service rejected the request: {message}")


def _error_message(response: httpx.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        return f"HTTP {response.status_code}"
    error = body.get("error") if isinstance(body, dict) else None
    if isinstance(error, dict) and error.get("message"):
        return str(error["message"])
    if isinstance(error, str) and error:
        return error
    return f"HTTP {response.status_code}"


async def chat(payload: dict, timeout: float) -> dict:
    """POST payload (model filled in if absent) and return the JSON reply."""
    payload = {"model": model(), **payload}
    async with httpx.AsyncClient(timeout=timeout) as client:
        response = await client.post(
            f"{OPENROUTER_BASE}/chat/completions",
            json=payload,
            headers={
                "Authorization": f"Bearer {os.environ['OPENROUTER_API_KEY']}",
                "Content-Type": "application/json",
            },
        )
    if not response.is_success:
        message = _error_message(response)
        logger.error("OpenRouter %s for model %s: %s", response.status_code, payload["model"], message)
        raise OpenRouterError(message, response.status_code)
    data = response.json()
    # OpenRouter can also report a failure in a 200 body.
    if "error" in data and not data.get("choices"):
        message = _error_message(response)
        logger.error("OpenRouter error for model %s: %s", payload["model"], message)
        raise OpenRouterError(message, response.status_code)
    return data


async def warn_if_model_unavailable() -> None:
    """Log a warning at startup if the configured model isn't in OpenRouter's public list."""
    configured = model()
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.get(f"{OPENROUTER_BASE}/models")
            response.raise_for_status()
            ids = {m["id"] for m in response.json()["data"]}
    except Exception as exc:
        logger.warning("Could not check OpenRouter model list: %s", exc)
        return
    if configured not in ids:
        logger.warning(
            "Configured OpenRouter model %r is not in OpenRouter's model list; "
            "research requests will fail. Set OPENROUTER_MODEL to a current model ID.",
            configured,
        )
