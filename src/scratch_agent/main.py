"""AgentCore Runtime entry point for the hand-built and the LangGraph agent, wired up.

AGENT_LOOP says which of the two this process is (loops.py).

The Runtime calls POST /invocations with the JSON payload and GET /ping for health.
BedrockAgentCoreApp serves both; it's only the HTTP shell, the same one the Strands agent uses,
so the two agents differ only in their loop.

Run locally from src/ (every setting in settings.py must be set):
    MODEL_REGION=... MODEL_ID=... GATEWAY_URL=... SESSIONS_TABLE=... AWS_REGION=... \
    COGNITO_ISSUER=... APP_CLIENT_ID=... TRACE_HMAC_SECRET=... \
    AGENT_LOOP=langgraph uv run python -m scratch_agent.main
(add LOCAL_PORT=8081 if something else already uses 8080)
"""

import logging
import os
from typing import Any

import boto3
from agent_from_scratch.mcp_tools.client import McpToolbox
from bedrock_agentcore.runtime import BedrockAgentCoreApp, RequestContext
from opentelemetry import trace
from starlette.responses import JSONResponse

from common.sessions import DynamoSessionStore, Session
from common.support import authorization_header, bearer_token
from common.token_verifier import CognitoTokenVerifier, InvalidTokenError
from scratch_agent.bedrock_llm import bedrock_llm, client_config
from scratch_agent.loops import load_loop
from scratch_agent.settings import ScratchSettings
from scratch_agent.support import answer
from scratch_agent.telemetry import Pseudonymizer, Telemetry, load_hmac_key

logger = logging.getLogger(__name__)
logging.basicConfig(level=logging.INFO)

MODEL_TIMEOUT_SECONDS = 60

app = BedrockAgentCoreApp()

# Read at start-up, so a missing setting stops the process before it accepts any request.
_settings = ScratchSettings.from_env()
_loop = load_loop(_settings.agent_loop)

# ONE Bedrock client for all requests: it holds no customer data, only the Runtime role's
# credentials, and boto3 clients are thread-safe. Building one per request would only add latency.
# The Gateway connection is the opposite: it carries the customer's token, so it is per request.
# Step 4. The key is read once, here: if it can't be read, the Runtime doesn't start (no
# request is ever traced with raw ids, or silently not traced). Without the ADOT wrapper
# (local runs), get_tracer returns a no-op tracer: the same code, no spans.
_telemetry = Telemetry(
    trace.get_tracer("scratch_agent"),
    Pseudonymizer(
        load_hmac_key(
            boto3.client("secretsmanager", region_name=_settings.sessions_region),
            _settings.trace_hmac_secret,
        )
    ),
    _settings.agent_loop,
)

_llm = _telemetry.traced_llm(
    bedrock_llm(
        boto3.client(
            "bedrock-runtime",
            region_name=_settings.model_region,
            config=client_config(MODEL_TIMEOUT_SECONDS),
        ),
        _settings.model_id,
    ),
    _settings.model_id,
)

# Step 3. The `sub` becomes the sessions' DynamoDB key, so it must be one we verified
# ourselves: if the Runtime's JWT check were ever removed, a forged token still can't read
# another user's conversation. Same verifier as the Gateway interceptor (common/).
_verifier = CognitoTokenVerifier(_settings.cognito_issuer, _settings.app_client_id)
# Shared like the Bedrock client: it holds no user data, only the Runtime role's credentials.
_sessions = DynamoSessionStore(
    boto3.resource("dynamodb", region_name=_settings.sessions_region).Table(
        _settings.sessions_table
    )
)


@app.entrypoint
def invoke(payload: Any, context: RequestContext) -> JSONResponse:
    # The Runtime already verified this token (inbound JWT auth) and forwards it because the
    # header is on its allowlist. No token here means a wiring bug: refuse, don't guess.
    authorization = authorization_header(context.request_headers if context else None)
    if authorization is None:
        logger.warning("invoke refused: no Authorization header reached the agent")
        return JSONResponse({"error": "not authorized"}, status_code=401)

    try:
        user_id = _verifier.verify(authorization)
    except InvalidTokenError as error:
        logger.warning("invoke refused: %s", error)  # the reason, never the token
        return JSONResponse({"error": "not authorized"}, status_code=401)

    # The Runtime's own session id: one id for routing, logs and the store. Without one
    # (a local call), the question is answered without memory.
    session_id = context.session_id if context else None
    session = Session(_sessions, user_id, session_id) if session_id else None

    token = bearer_token(authorization)  # McpToolbox adds "Bearer " itself
    reply = answer(
        payload,
        lambda: McpToolbox(_settings.gateway_url, token),
        _llm,
        loop=_loop,
        session=session,
        telemetry=_telemetry,
    )
    # Log the outcome, not the conversation or the token: both can hold personal data.
    logger.info(
        "invoke status=%s attempts=%s stop=%s",
        reply.status,
        reply.body.get("attempts"),
        reply.body.get("stop_reason"),
    )
    return JSONResponse(reply.body, status_code=reply.status)


def serve() -> None:
    """Start the HTTP server. Used locally and by scratch_runtime_main.py."""
    # The Runtime contract is port 8080. LOCAL_PORT only helps when 8080 is busy on a laptop.
    app.run(port=int(os.environ.get("LOCAL_PORT", "8080")))


if __name__ == "__main__":
    serve()
