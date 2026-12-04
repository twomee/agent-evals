"""AgentCore Runtime entry point: wires the support agent to the Runtime's HTTP contract.

The Runtime calls POST /invocations with the JSON payload and GET /ping for health.
Run locally from src/:  MODEL_REGION=... MODEL_ID=... uv run python -m agent.main
(add LOCAL_PORT=8081 if something else already uses 8080)
"""

import logging
import os
from typing import Any

from bedrock_agentcore.runtime import BedrockAgentCoreApp

from agent.settings import AgentSettings
from agent.support_agent import answer, build_agent

logger = logging.getLogger(__name__)
logging.basicConfig(level=logging.INFO)

app = BedrockAgentCoreApp()

# Built at start-up, so a missing setting stops the process before it accepts any request.
_agent = build_agent(AgentSettings.from_env())


@app.entrypoint
def invoke(payload: Any) -> dict[str, str]:
    result = answer(payload, _agent)
    # Log the outcome, not the conversation: prompts and answers can hold personal data.
    logger.info("invoke ok=%s", "response" in result)
    return result


def serve() -> None:
    """Start the HTTP server. Used by `python -m agent.main` locally and by runtime_main.py."""
    # The Runtime contract is port 8080. LOCAL_PORT only helps when 8080 is busy on a laptop.
    app.run(port=int(os.environ.get("LOCAL_PORT", "8080")))


if __name__ == "__main__":
    serve()
