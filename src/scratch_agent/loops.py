"""Which loop runs the agent, and the model it talks to. Everything around them is shared.

Two Runtimes run the same zip, and AGENT_LOOP tells each one which loop it is.
"""

from collections.abc import Callable
from typing import Any

from agent_from_scratch.shared.result import AgentResult

from scratch_agent.telemetry import Telemetry

# (question, model, tools, *, system_prompt, history) -> AgentResult
Loop = Callable[..., AgentResult]


class UnknownLoopError(ValueError):
    """AGENT_LOOP names no loop. Raised at start-up: the Runtime won't start."""


def load_loop(name: str, client: Any, model_id: str, telemetry: Telemetry) -> tuple[Loop, Any]:
    """The loop, and the model in the form that loop calls: a function, or a LangChain model."""
    # Imported here, so the hand-built agent never loads LangGraph.
    if name == "hand-built":
        from agent_from_scratch.manual.loop import run_agent

        from scratch_agent.bedrock_llm import bedrock_llm

        return run_agent, telemetry.traced_llm(bedrock_llm(client, model_id), model_id)
    if name == "langgraph":
        from langgraph_agent.model import bedrock_model
        from langgraph_agent.run import run_graph

        return run_graph, bedrock_model(client, model_id, telemetry)
    raise UnknownLoopError(f"AGENT_LOOP must be hand-built or langgraph, got {name!r}")
