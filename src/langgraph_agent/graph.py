"""The support agent's loop as a LangGraph graph, with our own step inside the loop.

    START -> model --(asked for tools)--> tools --> model
               \\--(answered)--> check_status --(status nobody looked up, once)--> model
                                     \\--(fine, or replaced)--> END

The first two nodes are the loop every agent has. check_status is why this is a graph: the rule
"never send a status that wasn't looked up" (common/fresh_status.py) is a step in the flow. In
the other two agents it wraps the loop, and running it again means starting from the beginning.

run_graph() takes the same arguments as agent-from-scratch's run_agent() and returns the same
AgentResult, so the rest of the agent (Gateway, memory, errors, traces) doesn't know which one
runs. The model and the tools are plain functions: LangGraph runs the steps, and doesn't need
LangChain's model or tool classes for that.

Not here, and in the hand-built loop: stopping early when the model repeats the same call. Only
the turn limit stops that.
"""

import operator
from typing import Annotated, TypedDict

from agent_from_scratch.manual.llm import LLMError
from agent_from_scratch.manual.loop import LLMFn, run_tool
from agent_from_scratch.manual.validation import validate
from agent_from_scratch.shared.result import AgentResult, ToolCallRecord
from agent_from_scratch.shared.tools import Tool
from langgraph.errors import GraphRecursionError
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph

from common.fresh_status import (
    LOOK_IT_UP,
    NOT_CHECKED,
    Attempt,
    found_order,
    is_lookup,
    is_unchecked,
)

MAX_TURNS = 10
# LangGraph counts steps, not turns: a turn is a model step and a tools step. Two more for
# check_status, which can run twice.
MAX_STEPS = 2 * MAX_TURNS + 2


class State(TypedDict):
    """What the steps share. A step returns only the keys it changes.

    With a reducer (operator.add), what a step returns is ADDED to the old value. Without one, it
    REPLACES it. messages has none on purpose: check_status must be able to take an answer out.
    """

    messages: list[dict]
    rechecked: bool  # check_status already sent the model back once
    tool_calls: Annotated[list[ToolCallRecord], operator.add]
    turns: Annotated[int, operator.add]
    input_tokens: Annotated[int, operator.add]
    output_tokens: Annotated[int, operator.add]


def build_graph(llm: LLMFn, tools: dict[str, Tool]) -> CompiledStateGraph:
    schemas = [tool.schema for tool in tools.values()]

    def model(state: State) -> dict:
        response = llm(state["messages"], schemas)
        return {
            "messages": [*state["messages"], response["message"]],
            "turns": 1,
            "input_tokens": response.get("prompt_eval_count", 0),
            "output_tokens": response.get("eval_count", 0),
        }

    def run_tools(state: State) -> dict:
        records = [_run_call(call, tools) for call in state["messages"][-1]["tool_calls"]]
        results = [{"role": "tool", "tool_name": r.name, "content": r.result} for r in records]
        return {"messages": [*state["messages"], *results], "tool_calls": records}

    graph = StateGraph(State)
    graph.add_node("model", model)
    graph.add_node("tools", run_tools)
    graph.add_node("check_status", check_status)

    graph.add_edge(START, "model")
    graph.add_conditional_edges("model", after_model, ["tools", "check_status"])
    graph.add_edge("tools", "model")
    graph.add_conditional_edges("check_status", after_check, ["model", END])
    return graph.compile()


def check_status(state: State) -> dict:
    """Let the answer through, send the model back to look the order up, or replace the answer."""
    *before, answer = state["messages"]
    looked_up = any(is_lookup(c.name) and found_order(c.result) for c in state["tool_calls"])
    if not is_unchecked(Attempt(answer.get("content"), looked_up)):
        return {}
    # Either way the unchecked answer leaves the state: if the model saw it, it would be one more
    # status to repeat.
    if state["rechecked"]:
        return {"messages": [*before, {"role": "assistant", "content": NOT_CHECKED}]}
    return {
        "messages": [*before, {"role": "user", "content": LOOK_IT_UP.strip()}],
        "rechecked": True,
    }


def after_model(state: State) -> str:
    return "tools" if state["messages"][-1].get("tool_calls") else "check_status"


def after_check(state: State) -> str:
    # The last message is an answer, or our instruction to look the order up.
    return END if state["messages"][-1]["role"] == "assistant" else "model"


def _run_call(call: dict, tools: dict[str, Tool]) -> ToolCallRecord:
    """Every call gets a result, also a bad one: the model reads the error and can fix it."""
    name = call["function"]["name"]
    arguments = call["function"].get("arguments") or {}
    tool = tools.get(name)
    if tool is None:
        text = f"error: there is no tool named {name!r}. Available: {', '.join(sorted(tools))}"
        return ToolCallRecord(name, arguments, text, failed=True)
    if problems := validate(arguments, tool.schema["function"].get("parameters", {})):
        text = f"error: invalid arguments for {name}: {'; '.join(problems)}"
        return ToolCallRecord(name, arguments, text, failed=True)
    text, failed = run_tool(tool, name, arguments)
    return ToolCallRecord(name, arguments, text, failed)


def run_graph(
    user_input: str,
    llm: LLMFn,
    tools: dict[str, Tool],
    *,
    system_prompt: str,
    history: list[dict] | None = None,
) -> AgentResult:
    state: State = {
        "messages": [
            {"role": "system", "content": system_prompt},
            *(history or []),
            {"role": "user", "content": user_input},
        ],
        "rechecked": False,
        "tool_calls": [],
        "turns": 0,
        "input_tokens": 0,
        "output_tokens": 0,
    }
    stop_reason, error = "answered", None
    try:
        # stream() gives the state after every step, so a run that fails halfway still knows its
        # calls and tokens. invoke() would only raise.
        steps = build_graph(llm, tools).stream(
            state, {"recursion_limit": MAX_STEPS}, stream_mode="values"
        )
        for after_step in steps:
            state = after_step
    except GraphRecursionError:
        stop_reason = "max_turns"
    except LLMError as failure:
        stop_reason, error = "llm_error", str(failure)
    return AgentResult(
        answer=state["messages"][-1].get("content") if stop_reason == "answered" else None,
        stop_reason=stop_reason,
        turns=state["turns"],
        tool_calls=state["tool_calls"],
        messages=state["messages"],
        input_tokens=state["input_tokens"],
        output_tokens=state["output_tokens"],
        error=error,
    )
