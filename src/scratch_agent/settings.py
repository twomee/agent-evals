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

    @classmethod
    def from_env(cls) -> "ScratchSettings":
        return cls(
            model_region=require_env("MODEL_REGION"),
            model_id=require_env("MODEL_ID"),
            gateway_url=require_env("GATEWAY_URL"),
        )
