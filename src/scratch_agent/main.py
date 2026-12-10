"""AgentCore Runtime entry point for the hand-built agent: the Runtime's HTTP contract, wired up.

The Runtime calls POST /invocations with the JSON payload and GET /ping for health.
BedrockAgentCoreApp serves both; it's only the HTTP shell, the same one the Strands agent uses,
so the two agents differ only in their loop.

Run locally from src/:
    MODEL_REGION=... MODEL_ID=... GATEWAY_URL=... uv run python -m scratch_agent.main
(add LOCAL_PORT=8081 if something else already uses 8080)
"""

import logging
import os
from typing import Any

import boto3
from agent_from_scratch.mcp_tools.client import McpToolbox
from bedrock_agentcore.runtime import BedrockAgentCoreApp, RequestContext
from starlette.responses import JSONResponse

from common.support import authorization_header, bearer_token
from scratch_agent.bedrock_llm import bedrock_llm, client_config
from scratch_agent.settings import ScratchSettings
from scratch_agent.support import answer

logger = logging.getLogger(__name__)
logging.basicConfig(level=logging.INFO)

MODEL_TIMEOUT_SECONDS = 60

app = BedrockAgentCoreApp()

# Read at start-up, so a missing setting stops the process before it accepts any request.
_settings = ScratchSettings.from_env()

# ONE Bedrock client for all requests: it holds no customer data, only the Runtime role's
# credentials, and boto3 clients are thread-safe. Building one per request would only add latency.
# The Gateway connection is the opposite: it carries the customer's token, so it is per request.
_llm = bedrock_llm(
    boto3.client(
        "bedrock-runtime",
        region_name=_settings.model_region,
        config=client_config(MODEL_TIMEOUT_SECONDS),
    ),
    _settings.model_id,
)


@app.entrypoint
def invoke(payload: Any, context: RequestContext) -> JSONResponse:
    # The Runtime already verified this token (inbound JWT auth) and forwards it because the
    # header is on its allowlist. No token here means a wiring bug: refuse, don't guess.
    authorization = authorization_header(context.request_headers if context else None)
    if authorization is None:
        logger.warning("invoke refused: no Authorization header reached the agent")
        return JSONResponse({"error": "not authorized"}, status_code=401)

    token = bearer_token(authorization)  # McpToolbox adds "Bearer " itself
    reply = answer(payload, lambda: McpToolbox(_settings.gateway_url, token), _llm)
    # Log the outcome, not the conversation or the token: both can hold personal data.
    logger.info("invoke status=%s stop=%s", reply.status, reply.body.get("stop_reason"))
    return JSONResponse(reply.body, status_code=reply.status)


def serve() -> None:
    """Start the HTTP server. Used locally and by scratch_runtime_main.py."""
    # The Runtime contract is port 8080. LOCAL_PORT only helps when 8080 is busy on a laptop.
    app.run(port=int(os.environ.get("LOCAL_PORT", "8080")))


if __name__ == "__main__":
    serve()
