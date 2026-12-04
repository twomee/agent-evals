"""The support agent: what it is told, which model it uses, and how one request is answered.

No HTTP and no AgentCore here, so it can be tested without a server or AWS.
"""

from collections.abc import Callable
from typing import Any

from strands import Agent
from strands.models.bedrock import BedrockModel

from agent.settings import AgentSettings

MAX_PROMPT_CHARS = 2000

SYSTEM_PROMPT = """You are the support assistant of an online shop.
Answer questions about the customer's orders. Be short and polite.
If you don't know something, say so. Never invent order details."""


class InvalidRequestError(ValueError):
    """The request payload can't be answered as sent. The message is safe to show the caller."""


def extract_prompt(payload: Any) -> str:
    """Validate the request before any model call, so bad input costs nothing."""
    if not isinstance(payload, dict):
        raise InvalidRequestError("payload must be a JSON object")
    prompt = payload.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        raise InvalidRequestError('payload needs a non-empty "prompt" string')
    if len(prompt) > MAX_PROMPT_CHARS:
        raise InvalidRequestError(f"prompt is longer than {MAX_PROMPT_CHARS} characters")
    return prompt.strip()


def build_agent(settings: AgentSettings) -> Agent:
    model = BedrockModel(model_id=settings.model_id, region_name=settings.model_region)
    # No tools yet: get_order arrives through the Gateway in the next issue.
    return Agent(model=model, system_prompt=SYSTEM_PROMPT, tools=[], callback_handler=None)


def answer(payload: Any, agent: Callable[[str], Any]) -> dict[str, str]:
    """Answer one request. Bad input becomes an error response, not an exception."""
    try:
        prompt = extract_prompt(payload)
    except InvalidRequestError as error:
        return {"error": str(error)}
    return {"response": str(agent(prompt)).strip()}
