"""AgentCore Runtime entry point: wires the support agent to the Runtime's HTTP contract.

The Runtime calls POST /invocations with the JSON payload and GET /ping for health.
Run locally from src/:  MODEL_REGION=... MODEL_ID=... GATEWAY_URL=... uv run python -m agent.main
(add LOCAL_PORT=8081 if something else already uses 8080)
"""

import logging
import os
from typing import Any

from bedrock_agentcore.runtime import BedrockAgentCoreApp, RequestContext

from agent.settings import AgentSettings
from agent.support_agent import answer, build_agent, gateway_tools

logger = logging.getLogger(__name__)
logging.basicConfig(level=logging.INFO)

app = BedrockAgentCoreApp()

# Read at start-up, so a missing setting stops the process before it accepts any request.
_settings = AgentSettings.from_env()


@app.entrypoint
def invoke(payload: Any, context: RequestContext) -> dict[str, str]:
    # The Runtime already verified this token (inbound JWT auth) and forwards it because the
    # header is on its allowlist. No token here means a wiring bug: refuse, don't guess.
    authorization = _authorization(context)
    if authorization is None:
        logger.warning("invoke refused: no Authorization header reached the agent")
        return {"error": "not authorized"}

    # One agent per request, built with THIS customer's token, closed at the end. A shared
    # agent would call tools with another customer's token and carry their conversation.
    def open_agent():
        return build_agent(_settings, tools=[gateway_tools(_settings.gateway_url, authorization)])

    result = answer(payload, open_agent)
    # Log the outcome, not the conversation or the token: both can hold personal data.
    logger.info("invoke ok=%s", "response" in result)
    return result


def _authorization(context: RequestContext | None) -> str | None:
    headers = (context.request_headers if context else None) or {}
    # Header names are case-insensitive; don't depend on how the Runtime spells it.
    value = next((v for k, v in headers.items() if k.lower() == "authorization"), None)
    return value if value and value.strip() else None


def serve() -> None:
    """Start the HTTP server. Used by `python -m agent.main` locally and by runtime_main.py."""
    # The Runtime contract is port 8080. LOCAL_PORT only helps when 8080 is busy on a laptop.
    app.run(port=int(os.environ.get("LOCAL_PORT", "8080")))


if __name__ == "__main__":
    serve()
