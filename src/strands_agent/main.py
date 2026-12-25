"""AgentCore Runtime entry point: wires the support agent to the Runtime's HTTP contract.

The Runtime calls POST /invocations with the JSON payload and GET /ping for health.
Run locally from src/:
    MODEL_REGION=... MODEL_ID=... GATEWAY_URL=... SESSIONS_TABLE=... AWS_REGION=... \
    COGNITO_ISSUER=... APP_CLIENT_ID=... uv run python -m strands_agent.main
(add LOCAL_PORT=8081 if something else already uses 8080)
"""

import logging
import os
from typing import Any

import boto3
from bedrock_agentcore.runtime import BedrockAgentCoreApp, RequestContext
from starlette.responses import JSONResponse

from common.sessions import DynamoSessionStore, Session
from common.support import authorization_header
from common.token_verifier import CognitoTokenVerifier, InvalidTokenError
from strands_agent.settings import AgentSettings
from strands_agent.support_agent import answer, build_agent, gateway_tools

logger = logging.getLogger(__name__)
logging.basicConfig(level=logging.INFO)

app = BedrockAgentCoreApp()

# Read at start-up, so a missing setting stops the process before it accepts any request.
_settings = AgentSettings.from_env()

# The `sub` is the conversations' key, so it must come from a token we verified ourselves: if the
# Runtime's own check were ever removed, a forged token still can't read someone's conversation.
_verifier = CognitoTokenVerifier(_settings.cognito_issuer, _settings.app_client_id)
# Shared by all requests: it holds no customer data, only the Runtime role's credentials.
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

    # Without a session id (a local call), the question is answered without memory.
    session_id = context.session_id
    session = Session(_sessions, user_id, session_id) if session_id else None

    # One agent per request, built with THIS customer's token, closed at the end. A shared
    # agent would call tools with another customer's token and carry their conversation.
    def open_agent(history: list[dict]):
        tools = [gateway_tools(_settings.gateway_url, authorization)]
        return build_agent(_settings, tools=tools, history=history)

    reply = answer(payload, open_agent, session=session)
    # Log the outcome, not the conversation or the token: both can hold personal data.
    logger.info("invoke status=%s attempts=%s", reply.status, reply.body.get("attempts"))
    return JSONResponse(reply.body, status_code=reply.status)


def serve() -> None:
    """Start the HTTP server. Used by `python -m strands_agent.main` and by runtime_main.py."""
    # The Runtime contract is port 8080. LOCAL_PORT only helps when 8080 is busy on a laptop.
    app.run(port=int(os.environ.get("LOCAL_PORT", "8080")))


if __name__ == "__main__":
    serve()
