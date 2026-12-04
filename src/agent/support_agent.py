"""The support agent: what it is told, which model and tools it uses, how one request is answered.

No HTTP and no AgentCore here, so it can be tested without a server or AWS.
"""

from collections.abc import Callable
from contextlib import AbstractContextManager
from typing import Any

from strands import Agent
from strands.models.bedrock import BedrockModel
from strands.tools.mcp import MCPClient

from agent.settings import AgentSettings

MAX_PROMPT_CHARS = 2000

SYSTEM_PROMPT = """You are the support assistant of an online shop.
Answer questions about the customer's orders. Be short and polite.

The customer is already signed in and identified. Never ask for their name, email, account
or any other detail to prove who they are: you can only ever see their own orders.
To answer about an order, call the get_order tool with the order ID the customer gave.
If they gave no order ID, ask for it. If the tool finds no order, say so plainly.
Only state order details the tool returned. Never invent order details or claim a lookup
you did not make."""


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


def gateway_tools(gateway_url: str, authorization: str) -> MCPClient:
    """The Gateway's tools, called with THIS customer's token.

    The token is the customer's, never the agent's: the Gateway and its interceptor must see
    who is asking, so every tool call reads that customer's data and only theirs (ADR 0002).
    """
    return MCPClient(url=gateway_url, headers={"Authorization": authorization})


def build_agent(settings: AgentSettings, tools: list[Any]) -> Agent:
    model = BedrockModel(model_id=settings.model_id, region_name=settings.model_region)
    return Agent(model=model, system_prompt=SYSTEM_PROMPT, tools=tools, callback_handler=None)


# Opens an agent for one request and closes it afterwards (an Agent is a context manager:
# leaving the `with` closes its MCP connection).
AgentOpener = Callable[[], AbstractContextManager[Callable[[str], Any]]]


def answer(payload: Any, open_agent: AgentOpener) -> dict[str, str]:
    """Answer one request. Bad input becomes an error response, and never opens an agent."""
    try:
        prompt = extract_prompt(payload)
    except InvalidRequestError as error:
        return {"error": str(error)}
    with open_agent() as agent:
        return {"response": str(agent(prompt)).strip()}
