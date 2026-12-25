"""Run the graph the way the rest of the agent expects a loop to run.

Same arguments as agent-from-scratch's run_agent(), same AgentResult back. So the Gateway, the
memory, the errors and the traces (scratch_agent/support.py) don't know which loop they are around.
"""

from agent_from_scratch.manual.llm import LLMError
from agent_from_scratch.shared.result import AgentResult, ToolCallRecord
from agent_from_scratch.shared.tools import Tool
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.tools import BaseTool, StructuredTool
from langgraph.errors import GraphRecursionError

from langgraph_agent.graph import build_graph

MAX_TURNS = 10
# LangGraph counts steps, not turns: a turn is a model step and a tools step. Two more for
# check_status, which can run twice.
MAX_STEPS = 2 * MAX_TURNS + 2


def run_graph(
    user_input: str,
    model: BaseChatModel,
    tools: dict[str, Tool],
    *,
    system_prompt: str,
    history: list[dict] | None = None,
) -> AgentResult:
    graph = build_graph(model, [to_langchain(t) for t in tools.values()], system_prompt)
    question = {"messages": [*(history or []), HumanMessage(user_input)]}

    # "updates" gives what each step returned. The final state is not enough: it has lost the
    # answers check_status took out, and those cost tokens too.
    replies: list[AIMessage] = []
    produced: list = []
    stop_reason, error = "answered", None
    try:
        for step in graph.stream(question, {"recursion_limit": MAX_STEPS}, stream_mode="updates"):
            for node, update in step.items():
                messages = (update or {}).get("messages", [])
                produced += messages
                if node == "model":
                    replies += messages
    except GraphRecursionError:
        stop_reason = "max_turns"
    except LLMError as failure:
        stop_reason, error = "llm_error", str(failure)

    usage = [reply.usage_metadata or {} for reply in replies]
    return AgentResult(
        answer=str(_last_answer(produced).text) if stop_reason == "answered" else None,
        stop_reason=stop_reason,
        turns=len(replies),
        tool_calls=_records(replies, produced),
        input_tokens=sum(u.get("input_tokens", 0) for u in usage),
        output_tokens=sum(u.get("output_tokens", 0) for u in usage),
        error=error,
    )


def to_langchain(tool: Tool) -> BaseTool:
    """The Gateway's tool, as LangChain wants it. The function and the JSON Schema stay the same."""
    function = tool.schema["function"]
    return StructuredTool.from_function(
        func=tool.fn,
        name=function["name"],
        description=function.get("description") or function["name"],
        args_schema=function.get("parameters") or {"type": "object", "properties": {}},
    )


def _last_answer(produced: list) -> AIMessage:
    return next(m for m in reversed(produced) if isinstance(m, AIMessage))


def _records(replies: list[AIMessage], produced: list) -> list[ToolCallRecord]:
    results = {m.tool_call_id: m for m in produced if isinstance(m, ToolMessage)}
    return [
        ToolCallRecord(call["name"], call["args"], str(result.content), result.status == "error")
        for reply in replies
        for call in reply.tool_calls
        if (result := results.get(call["id"]))  # none: the run stopped before this call
    ]
