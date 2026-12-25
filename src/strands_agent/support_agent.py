"""The support agent: what it is told, which model and tools it uses, how one request is answered.

No HTTP and no AgentCore here, so it can be tested without a server or AWS.

Memory is ours (common/sessions.py), the same as the hand-built agent's. Strands' own session
manager stays off: with both, every earlier turn would reach the model twice.
"""

import logging
from collections.abc import Callable
from contextlib import AbstractContextManager
from typing import Any

from strands import Agent
from strands.models.bedrock import BedrockModel
from strands.tools.mcp import MCPClient

from common.fresh_status import Attempt, answer_with_fresh_status, found_order, is_lookup
from common.sessions import InvalidSessionError, Session, SessionStoreError

# Shared with the hand-built agent, so both get the same prompt and the same input checks.
from common.support import (  # noqa: F401 - re-exported for callers and tests
    MAX_PROMPT_CHARS,
    SYSTEM_PROMPT,
    InvalidRequestError,
    Reply,
    extract_prompt,
)
from strands_agent.settings import AgentSettings

logger = logging.getLogger(__name__)


def gateway_tools(gateway_url: str, authorization: str) -> MCPClient:
    """The Gateway's tools, called with THIS customer's token.

    The token is the customer's, never the agent's: the Gateway and its interceptor must see
    who is asking, so every tool call reads that customer's data and only theirs (ADR 0002).
    """
    return MCPClient(url=gateway_url, headers={"Authorization": authorization})


def build_agent(settings: AgentSettings, tools: list[Any], history: list[dict]) -> Agent:
    model = BedrockModel(model_id=settings.model_id, region_name=settings.model_region)
    return Agent(
        model=model,
        system_prompt=SYSTEM_PROMPT,
        tools=tools,
        messages=as_strands_messages(history),
        callback_handler=None,
    )


def as_strands_messages(history: list[dict]) -> list[dict]:
    """The store keeps plain text; Strands wants Bedrock's shape, a list of content blocks."""
    return [{"role": m["role"], "content": [{"text": m["content"]}]} for m in history]


# Opens an agent that knows these earlier turns, for one request, and closes it afterwards (an
# Agent is a context manager: leaving the `with` closes its MCP connection).
AgentOpener = Callable[[list[dict]], AbstractContextManager[Any]]


def answer(payload: Any, open_agent: AgentOpener, *, session: Session | None = None) -> Reply:
    """Answer one request. Bad input or a lost history never opens an agent.

    session None: a one-shot question (no earlier turns, nothing saved).
    Same statuses as the hand-built agent: 400 for the caller's fault, 503 for an outage.
    """
    try:
        prompt = extract_prompt(payload)
        history = session.history() if session else []
    except (InvalidRequestError, InvalidSessionError) as error:
        return Reply(400, {"error": str(error)})
    except SessionStoreError as error:
        # Without its history the answer could be wrong: fail before anything costs.
        logger.error("session load failed: %s", error)
        return Reply(503, {"error": "the conversation is unavailable, try again later"})

    def ask(text: str) -> Attempt:
        # A new agent per attempt: Strands keeps an agent's own messages, and the second attempt
        # must not see the first one's answer.
        with open_agent(history) as agent:
            response = str(agent(text)).strip()
            return Attempt(response, looked_up(agent.messages[len(history) :]))

    checked = answer_with_fresh_status(ask, prompt)
    # The customer's own words, not the prompt of a second attempt.
    saved = bool(session and checked.answer) and session.save(prompt, checked.answer)
    meta = {
        "history_turns": len(history) // 2,
        "session_saved": saved,
        "attempts": checked.attempts,
        "status_replaced": checked.replaced,
    }
    return Reply(200, {"response": checked.answer, **meta})


def looked_up(messages: list[dict]) -> bool:
    """Did get_order find an order? Strands records a call and its result as content blocks."""
    blocks = [block for message in messages for block in message["content"]]
    lookups = {
        b["toolUse"]["toolUseId"]
        for b in blocks
        if "toolUse" in b and is_lookup(b["toolUse"]["name"])
    }
    return any(
        b["toolResult"]["toolUseId"] in lookups
        and b["toolResult"].get("status") == "success"
        and found_order("".join(c.get("text", "") for c in b["toolResult"]["content"]))
        for b in blocks
        if "toolResult" in b
    )
