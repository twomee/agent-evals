"""One request to the hand-built support agent: tools from the Gateway, the loop, a reply.

No HTTP and no AgentCore here, so all of it is tested with fakes.

    payload --> check the prompt --> load the session's earlier turns (step 3)
            --> open the Gateway (customer's token) --> tools/list --> get_order there?
            --> run_agent(prompt, bedrock_llm, tools, history) --> save the turn --> Reply

Every way it can fail maps to one status (decided for step 2, see STATUS.md):
    bad prompt                 400   the caller's fault; costs no model call
    bad session id             400   the caller's fault; never reaches DynamoDB
    session can't be loaded    503   without its history the answer could be wrong
    Gateway unreachable        503   after one retry; the caller may try again later
    get_order missing          503   the core tool: without it the agent would guess
    Gateway lists no tools     500   a setup bug, not an outage; retrying won't help
    model unreachable          503   the loop stopped with llm_error
    loop gave up               500   max_turns, loop_detected, ...: no answer to give

Saving the turn can fail after the model answered: the answer still goes back (200), with
session_saved=false, because it was already produced and paid for. The next question just
won't remember this turn.
"""

import logging
import time
from collections.abc import Callable
from contextlib import AbstractContextManager, ExitStack
from dataclasses import dataclass, field
from typing import Any, Protocol

from agent_from_scratch.manual.loop import LLMFn, run_agent
from agent_from_scratch.mcp_tools.client import McpConnectionError
from agent_from_scratch.shared.result import AgentResult
from agent_from_scratch.shared.tools import Tool

from common.support import SYSTEM_PROMPT, InvalidRequestError, extract_prompt
from scratch_agent.sessions import InvalidSessionError, SessionStore, SessionStoreError
from scratch_agent.telemetry import Telemetry

logger = logging.getLogger(__name__)

# The agent can't do its job without these. The Gateway names tools <target>___<tool>.
REQUIRED_TOOLS = ("get_order",)
CONNECT_ATTEMPTS = 2  # one retry: enough for a blip, short enough to stay inside the request
RETRY_WAIT_SECONDS = 0.5


class Toolbox(Protocol):
    def tools(self) -> dict[str, Tool]: ...


# Opens the Gateway for one request and closes it afterwards (McpToolbox, or a fake in tests).
ToolboxOpener = Callable[[], AbstractContextManager[Toolbox]]


@dataclass(frozen=True)
class Reply:
    status: int
    body: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Session:
    """Whose conversation this is. user_id comes from the VERIFIED token, never the payload."""

    store: SessionStore
    user_id: str
    session_id: str


class ToolsUnavailableError(Exception):
    """Temporary: the Gateway or a required tool is down. 503."""


class ToolsMisconfiguredError(Exception):
    """Permanent until someone fixes the setup: the Gateway lists no tools. 500."""


def has_tool(tools: dict[str, Tool], wanted: str) -> bool:
    return any(name == wanted or name.endswith(f"___{wanted}") for name in tools)


def check_tools(tools: dict[str, Tool]) -> None:
    """Refuse to run without the core tool: the model can't ask for a tool it can't see."""
    if not tools:
        raise ToolsMisconfiguredError("the Gateway listed no tools")
    missing = [name for name in REQUIRED_TOOLS if not has_tool(tools, name)]
    if missing:
        raise ToolsUnavailableError(f"required tool missing: {', '.join(missing)}")


def answer(
    payload: Any,
    open_toolbox: ToolboxOpener,
    llm: LLMFn,
    *,
    session: Session | None = None,
    telemetry: Telemetry | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> Reply:
    """Answer one request. Bad input never opens the Gateway or calls the model.

    session None: a one-shot question (no earlier turns, nothing saved).
    telemetry None: no spans (tests, local runs). `llm` is wrapped by the caller, once.
    """
    try:
        prompt = extract_prompt(payload)
    except InvalidRequestError as error:
        return Reply(400, {"error": str(error)})

    # Before the Gateway and the model: if the history is gone, fail before anything costs.
    try:
        history = session.store.load(session.user_id, session.session_id) if session else []
    except InvalidSessionError as error:
        return Reply(400, {"error": str(error)})
    except SessionStoreError as error:
        logger.error("session load failed: %s", error)
        return Reply(503, {"error": "the conversation is unavailable, try again later"})

    try:
        with ExitStack() as stack:
            toolbox = _connect(stack, open_toolbox, sleep)
            tools = _list_tools(toolbox)
            check_tools(tools)
            result = _run(prompt, llm, tools, history, session, telemetry)
    except ToolsMisconfiguredError as error:
        logger.error("tools misconfigured: %s", error)
        return Reply(500, {"error": "the agent is not set up correctly"})
    except ToolsUnavailableError as error:
        logger.warning("tools unavailable: %s", error)
        return Reply(503, {"error": "order lookup is unavailable, try again later"})

    saved = _save_turn(session, prompt, result)
    return _reply(result, history_turns=len(history) // 2, session_saved=saved)


def _run(
    prompt: str,
    llm: LLMFn,
    tools: dict[str, Tool],
    history: list[dict],
    session: Session | None,
    telemetry: Telemetry | None,
) -> AgentResult:
    if telemetry is None:
        return run_agent(prompt, llm, tools, system_prompt=SYSTEM_PROMPT, history=history)
    # The span covers the loop only (like Strands' invoke_agent), so the two compare fairly.
    with telemetry.agent_span(
        user_id=session.user_id if session else None,
        session_id=session.session_id if session else None,
    ) as span:
        result = run_agent(
            prompt,
            llm,
            telemetry.traced_tools(tools),
            system_prompt=SYSTEM_PROMPT,
            history=history,
        )
        telemetry.record_result(span, result, history_turns=len(history) // 2)
        return result


def _save_turn(session: Session | None, prompt: str, result: AgentResult) -> bool:
    """Save question + answer as one turn. Only answered turns: a failed one has no answer."""
    if session is None or result.stop_reason != "answered" or not result.answer:
        return False
    try:
        session.store.save_turn(session.user_id, session.session_id, prompt, result.answer.strip())
    except SessionStoreError as error:
        logger.error("session save failed, the answer still goes back: %s", error)
        return False
    return True


def _connect(stack: ExitStack, open_toolbox: ToolboxOpener, sleep) -> Toolbox:
    for attempt in range(1, CONNECT_ATTEMPTS + 1):
        try:
            return stack.enter_context(open_toolbox())
        except McpConnectionError as error:
            # McpToolbox folds 401s and outages into one error type, so both get the retry.
            # A 401 is rare here: the Runtime checked the same token a moment ago.
            if attempt == CONNECT_ATTEMPTS:
                raise ToolsUnavailableError(f"cannot connect to the Gateway: {error}") from error
            sleep(RETRY_WAIT_SECONDS * attempt)
    raise AssertionError("unreachable")  # pragma: no cover


def _list_tools(toolbox: Toolbox) -> dict[str, Tool]:
    try:
        return toolbox.tools()
    except Exception as error:  # the MCP SDK raises many types; all mean "no tool list"
        raise ToolsUnavailableError(
            f"tools/list failed: {type(error).__name__}: {error}"
        ) from error


def _reply(result: AgentResult, *, history_turns: int, session_saved: bool) -> Reply:
    # Metadata only (names and counts, no user text): the eval reads it for trajectory and cost.
    meta = {
        "stop_reason": result.stop_reason,
        "turns": result.turns,
        "tools": [call.name for call in result.tool_calls],
        "input_tokens": result.input_tokens,
        "output_tokens": result.output_tokens,
        "history_turns": history_turns,  # earlier turns sent: input_tokens grows with it
        "session_saved": session_saved,
    }
    if result.stop_reason == "answered" and result.answer:
        return Reply(200, {"response": result.answer.strip(), **meta})
    if result.stop_reason == "llm_error":
        logger.warning("model call failed: %s", result.error)
        return Reply(503, {"error": "the model is unavailable, try again later", **meta})
    logger.warning("the loop stopped without an answer: %s", result.stop_reason)
    return Reply(500, {"error": "the agent could not finish this request", **meta})
