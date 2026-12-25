"""The hand-built agent's settings, read once from environment variables. Missing ones fail."""

from dataclasses import dataclass

from common.config import require_env


@dataclass(frozen=True)
class ScratchSettings:
    # Where the model runs. Not the Runtime's region: see the ADR 0001 amendment.
    model_region: str
    # A Bedrock model or inference profile ID, e.g. global.amazon.nova-2-lite-v1:0
    model_id: str
    # The Gateway's MCP endpoint (template output GatewayUrl): where the agent's tools are.
    gateway_url: str
    # Step 3: the DynamoDB table with the sessions, in the Runtime's own region.
    sessions_table: str
    sessions_region: str
    # Step 3: the agent verifies the caller's token itself, to get a `sub` it can use as a key.
    cognito_issuer: str
    app_client_id: str
    # Step 4: the Secrets Manager secret (ARN or name) holding the key that pseudonymizes ids
    # in traces (the user's `sub`, tool arguments). See telemetry.py.
    trace_hmac_secret: str
    # Which loop runs the agent: hand-built or langgraph. See loops.py.
    agent_loop: str

    @classmethod
    def from_env(cls) -> "ScratchSettings":
        return cls(
            model_region=require_env("MODEL_REGION"),
            model_id=require_env("MODEL_ID"),
            gateway_url=require_env("GATEWAY_URL"),
            sessions_table=require_env("SESSIONS_TABLE"),
            # AWS_REGION is set by the Runtime itself. Required, never guessed: a table name
            # in the wrong region is a "table not found" on the first request.
            sessions_region=require_env("AWS_REGION"),
            cognito_issuer=require_env("COGNITO_ISSUER"),
            app_client_id=require_env("APP_CLIENT_ID"),
            trace_hmac_secret=require_env("TRACE_HMAC_SECRET"),
            agent_loop=require_env("AGENT_LOOP"),
        )
