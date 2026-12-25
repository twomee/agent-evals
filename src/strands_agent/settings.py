"""The agent's settings, read once from environment variables. Missing settings fail loudly."""

from dataclasses import dataclass

from common.config import require_env


@dataclass(frozen=True)
class AgentSettings:
    # Where the model runs. Not the Runtime's region: see the ADR 0001 amendment.
    model_region: str
    # A Bedrock model or inference profile ID, e.g. global.amazon.nova-2-lite-v1:0
    model_id: str
    # The Gateway's MCP endpoint (template output GatewayUrl): where the agent's tools are.
    gateway_url: str
    # The DynamoDB table with the conversations, in the Runtime's own region.
    sessions_table: str
    sessions_region: str
    # The agent verifies the caller's token itself, to get a `sub` it can use as a key.
    cognito_issuer: str
    app_client_id: str

    @classmethod
    def from_env(cls) -> "AgentSettings":
        return cls(
            model_region=require_env("MODEL_REGION"),
            model_id=require_env("MODEL_ID"),
            gateway_url=require_env("GATEWAY_URL"),
            sessions_table=require_env("SESSIONS_TABLE"),
            # Set by the Runtime itself. Required, never guessed (see scratch_agent/settings.py).
            sessions_region=require_env("AWS_REGION"),
            cognito_issuer=require_env("COGNITO_ISSUER"),
            app_client_id=require_env("APP_CLIENT_ID"),
        )
