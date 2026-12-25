"""LangChain's Bedrock model, with our traces and our error type. The graph just calls it."""

from typing import Any

from agent_from_scratch.manual.llm import LLMError
from botocore.exceptions import BotoCoreError, ClientError
from langchain_aws import ChatBedrockConverse
from langchain_core.outputs import ChatResult
from pydantic import PrivateAttr

from scratch_agent.bedrock_llm import DEFAULT_MAX_TOKENS, NOT_AN_ANSWER, as_llm_error
from scratch_agent.telemetry import Telemetry


class TracedBedrock(ChatBedrockConverse):
    """Every call to the model goes through _generate, so that is where the span opens."""

    _telemetry: Telemetry = PrivateAttr()

    def _generate(self, messages: list, *args: Any, **kwargs: Any) -> ChatResult:
        with self._telemetry.chat_span(self.model_id) as span:
            try:
                result = super()._generate(messages, *args, **kwargs)
            except (ClientError, BotoCoreError) as error:
                raise as_llm_error(error, self.model_id) from error
            reply = result.generations[0].message
            stop = reply.response_metadata.get("stopReason")
            if stop in NOT_AN_ANSWER:  # half an answer is no answer
                raise LLMError(f"the model stopped with {stop!r}: no complete reply")
            usage = reply.usage_metadata or {}
            self._telemetry.record_chat(
                span,
                input_tokens=usage.get("input_tokens", 0),
                output_tokens=usage.get("output_tokens", 0),
                requested_tools=[call["name"] for call in reply.tool_calls],
            )
            return result


def bedrock_model(client: Any, model_id: str, telemetry: Telemetry) -> TracedBedrock:
    """client: the boto3 "bedrock-runtime" client, which does the retries (client_config())."""
    model = TracedBedrock(
        client=client,
        # The second client only looks up application inference profiles, which we don't use.
        # Passed so that LangChain doesn't build one of its own.
        bedrock_client=client,
        model=model_id,
        temperature=0,
        max_tokens=DEFAULT_MAX_TOKENS,
    )
    model._telemetry = telemetry
    return model
