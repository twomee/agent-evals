"""The support agent: what it is told, which model and tools it uses, how one request is answered.

No HTTP and no AgentCore here, so it can be tested without a server or AWS.
"""

from collections.abc import Callable
from contextlib import AbstractContextManager
from typing import Any

from strands import Agent
from strands.models.bedrock import BedrockModel
from strands.tools.mcp import MCPClient

# Shared with the hand-built agent, so both get the same prompt and the same input checks.
from common.support import (  # noqa: F401 - re-exported for callers and tests
    MAX_PROMPT_CHARS,
    SYSTEM_PROMPT,
    InvalidRequestError,
    extract_prompt,
)
from strands_agent.settings import AgentSettings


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
