"""The support agent as a LangGraph graph: the usual loop, plus one step of our own.

    START -> model --(asked for tools)--> tools --> model
               \\--(answered)--> check_status --(status nobody looked up, once)--> model
                                     \\--(fine, or replaced)--> END

model and tools are the same as in agent-from-scratch's langgraph_agent (Part 14). check_status
is new: the rule "never send a status that wasn't looked up" (common/fresh_status.py) as a step
of the graph. In the other two agents that rule wraps the loop and starts the whole run again.
"""

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import (
    AIMessage,
    AnyMessage,
    HumanMessage,
    RemoveMessage,
    SystemMessage,
    ToolMessage,
)
from langchain_core.tools import BaseTool
from langgraph.graph import END, START, MessagesState, StateGraph
from langgraph.graph.state import CompiledStateGraph
from langgraph.prebuilt import ToolNode, tools_condition

from common.fresh_status import (
    LOOK_IT_UP,
    NOT_CHECKED,
    Attempt,
    found_order,
    is_lookup,
    is_unchecked,
)


def build_graph(
    model: BaseChatModel, tools: list[BaseTool], system_prompt: str
) -> CompiledStateGraph:
    bound = model.bind_tools(tools)

    def call_model(state: MessagesState) -> dict:
        reply = bound.invoke([SystemMessage(system_prompt), *state["messages"]])
        return {"messages": [reply]}  # MessagesState APPENDS this

    graph = StateGraph(MessagesState)
    graph.add_node("model", call_model)
    graph.add_node("tools", ToolNode(tools, handle_tool_errors=True))
    graph.add_node("check_status", check_status)

    graph.add_edge(START, "model")
    # tools_condition says "tools" or END. Our END is not the end yet: the answer is checked first.
    graph.add_conditional_edges("model", tools_condition, {"tools": "tools", END: "check_status"})
    graph.add_edge("tools", "model")
    graph.add_conditional_edges("check_status", after_check, ["model", END])
    return graph.compile()


def check_status(state: MessagesState) -> dict:
    """Let the answer through, send the model back to look the order up, or replace the answer."""
    messages = state["messages"]
    answer = messages[-1]
    if not is_unchecked(Attempt(str(answer.text), looked_up(messages))):
        return {}
    # MessagesState only appends, so taking a message out is an instruction too. The answer must
    # go: if the model saw it, it would be one more status to repeat.
    remove = RemoveMessage(answer.id)
    if any(m.content == LOOK_IT_UP for m in messages):  # sent back once already
        return {"messages": [remove, AIMessage(NOT_CHECKED)]}
    return {"messages": [remove, HumanMessage(LOOK_IT_UP)]}


def after_check(state: MessagesState) -> str:
    # The last message is an answer, or our request to look the order up.
    return "model" if isinstance(state["messages"][-1], HumanMessage) else END


def looked_up(messages: list[AnyMessage]) -> bool:
    # The history holds only questions and answers, so every ToolMessage is from this question.
    return any(
        isinstance(m, ToolMessage) and is_lookup(m.name) and found_order(m.content)
        for m in messages
    )
