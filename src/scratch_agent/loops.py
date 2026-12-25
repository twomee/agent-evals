"""Which loop runs the agent. Everything around the loop is the same code for both.

Two Runtimes run the same zip, and AGENT_LOOP tells each one which loop it is.
"""

from collections.abc import Callable

from agent_from_scratch.shared.result import AgentResult

# (question, llm, tools, *, system_prompt, history) -> AgentResult
Loop = Callable[..., AgentResult]


class UnknownLoopError(ValueError):
    """AGENT_LOOP names no loop. Raised at start-up: the Runtime won't start."""


def load_loop(name: str) -> Loop:
    # Imported here, so the hand-built agent never loads LangGraph.
    if name == "hand-built":
        from agent_from_scratch.manual.loop import run_agent

        return run_agent
    if name == "langgraph":
        from langgraph_agent.graph import run_graph

        return run_graph
    raise UnknownLoopError(f"AGENT_LOOP must be hand-built or langgraph, got {name!r}")
