"""Step 4: OpenTelemetry spans for the hand-built agent, metadata only.

Spans are opened by WRAPPING the loop's two injected dependencies (decided in step 4):

    invoke_agent <loop>             agent_span(): around the loop
    ├─ chat <model>                 chat_span(): around each model call
    │  └─ Bedrock Runtime.Converse  botocore's own span (ADOT), nested under ours
    └─ execute_tool <name>          traced_tools(): around each tool fn
       └─ MCP tools/call            the MCP client's own span, nested under ours

Why wrap instead of implementing the loop's Tracer: the loop reports a call only after it
ended. A span built then can't be the PARENT of the spans opened during the call (botocore,
MCP), because it didn't exist yet. Wrapping opens ours first, so it is the active span while
the call runs and every span inside attaches to it, with no ids passed around.

Privacy: no prompt, answer or tool result ever goes on a span. Identifiers that link a person
to data (the user's `sub`, tool arguments such as the order id) go through an HMAC with a key
from Secrets Manager: comparable (same input, same value), not reversible without the key.
A plain SHA-256 would not do: order ids are a small space, so hashing every candidate reverses
them in seconds.

Exceptions: OTel's defaults would copy the exception's message into the span (as an event and
as the status text). Messages can carry arguments, so both are off and the span gets the
error's type only.
"""

import hashlib
import hmac
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from typing import Any

from agent_from_scratch.manual.loop import LLMFn
from agent_from_scratch.shared.result import AgentResult
from agent_from_scratch.shared.tools import Tool
from botocore.exceptions import BotoCoreError, ClientError
from opentelemetry import trace
from opentelemetry.trace import Span, SpanKind, Status, StatusCode

PROVIDER = "aws.bedrock"
MIN_KEY_BYTES = 32  # HMAC-SHA256's block is 64 bytes; under 32 the key is the weak part
DIGEST_HEX_CHARS = 32  # 128 bits: no collisions at our scale, half the size of the full digest
# Custom attributes (not in the GenAI conventions) get our own prefix, so they never clash.
ARG_PREFIX = "app.tool.arg."


class TelemetryConfigError(RuntimeError):
    """The HMAC key can't be read or is too weak. Raised at start-up: the Runtime won't start."""


class Pseudonymizer:
    """HMAC-SHA256 of an identifier: the same id always gives the same value, so traces can be
    grouped and searched (hash the id from a complaint, then look it up), but the logs alone
    link no one to anything."""

    def __init__(self, key: bytes):
        if len(key) < MIN_KEY_BYTES:
            raise TelemetryConfigError(f"HMAC key must be at least {MIN_KEY_BYTES} bytes")
        self._key = key

    def __call__(self, value: str) -> str:
        digest = hmac.new(self._key, value.encode("utf-8"), hashlib.sha256).hexdigest()
        return digest[:DIGEST_HEX_CHARS]


def load_hmac_key(secrets_client: Any, secret_id: str) -> bytes:
    """Read the key once, at start-up. Any failure stops the process: tracing raw ids instead,
    or tracing nothing, would both be silent fallbacks."""
    try:
        value = secrets_client.get_secret_value(SecretId=secret_id)["SecretString"]
    except ClientError as error:
        code = error.response.get("Error", {}).get("Code", "ClientError")
        raise TelemetryConfigError(f"cannot read the trace HMAC key: {code}") from error
    except (BotoCoreError, KeyError) as error:
        raise TelemetryConfigError(
            f"cannot read the trace HMAC key: {type(error).__name__}"
        ) from error
    return value.encode("utf-8")


@dataclass(frozen=True)
class Telemetry:
    tracer: trace.Tracer
    pseudonymize: Pseudonymizer
    agent_name: str  # which loop: hand-built or langgraph

    @contextmanager
    def chat_span(self, model_id: str) -> Iterator[Span]:
        """Around one model call. record_chat() adds what came back."""
        with self.tracer.start_as_current_span(
            f"chat {model_id}",
            kind=SpanKind.CLIENT,
            record_exception=False,
            set_status_on_exception=False,
        ) as span:
            span.set_attribute("gen_ai.operation.name", "chat")
            span.set_attribute("gen_ai.provider.name", PROVIDER)
            span.set_attribute("gen_ai.request.model", model_id)
            try:
                yield span
            except Exception as error:
                _fail(span, error)
                raise

    @staticmethod
    def record_chat(
        span: Span, *, input_tokens: int, output_tokens: int, requested_tools: list[str]
    ) -> None:
        span.set_attribute("gen_ai.usage.input_tokens", input_tokens)
        span.set_attribute("gen_ai.usage.output_tokens", output_tokens)
        # Which tools the model asked for: names only, never the arguments it chose.
        span.set_attribute("app.requested_tools", requested_tools)

    def traced_llm(self, llm: LLMFn, model_id: str) -> LLMFn:
        def call(messages: list[dict], schemas: list[dict]) -> dict:
            with self.chat_span(model_id) as span:
                response = llm(messages, schemas)
                calls = response.get("message", {}).get("tool_calls") or []
                self.record_chat(
                    span,
                    input_tokens=response.get("prompt_eval_count", 0),
                    output_tokens=response.get("eval_count", 0),
                    requested_tools=[c["function"]["name"] for c in calls],
                )
                return response

        return call

    def traced_tools(self, tools: dict[str, Tool]) -> dict[str, Tool]:
        return {
            name: replace(tool, fn=self._traced_tool(name, tool.fn)) for name, tool in tools.items()
        }

    def _traced_tool(self, name: str, fn):
        def call(**arguments: Any) -> str:
            with self.tracer.start_as_current_span(
                f"execute_tool {name}",
                kind=SpanKind.INTERNAL,
                record_exception=False,
                set_status_on_exception=False,
            ) as span:
                span.set_attribute("gen_ai.operation.name", "execute_tool")
                span.set_attribute("gen_ai.tool.name", name)
                for key, value in sorted(arguments.items()):
                    span.set_attribute(ARG_PREFIX + key, self.pseudonymize(str(value)))
                try:
                    result = fn(**arguments)
                except Exception as error:
                    _fail(span, error)
                    raise
                span.set_attribute("app.tool.result_chars", len(result))  # the size, not the text
                return result

        return call

    @contextmanager
    def agent_span(self, *, user_id: str | None, session_id: str | None) -> Iterator[Span]:
        with self.tracer.start_as_current_span(
            f"invoke_agent {self.agent_name}",
            kind=SpanKind.INTERNAL,
            record_exception=False,
            set_status_on_exception=False,
        ) as span:
            span.set_attribute("gen_ai.operation.name", "invoke_agent")
            span.set_attribute("gen_ai.agent.name", self.agent_name)
            if session_id:
                span.set_attribute("session.id", session_id)  # random, AgentCore-issued
            if user_id:
                span.set_attribute("user.id", self.pseudonymize(user_id))
            try:
                yield span
            except Exception as error:
                _fail(span, error)
                raise

    @staticmethod
    def record_result(span: Span, result: AgentResult, *, history_turns: int) -> None:
        span.set_attribute("app.stop_reason", result.stop_reason)
        span.set_attribute("app.turns", result.turns)
        span.set_attribute("app.tool_calls", len(result.tool_calls))
        span.set_attribute("app.failed_tool_calls", sum(c.failed for c in result.tool_calls))
        span.set_attribute("app.history_turns", history_turns)
        span.set_attribute("gen_ai.usage.input_tokens", result.input_tokens)
        span.set_attribute("gen_ai.usage.output_tokens", result.output_tokens)
        if result.stop_reason != "answered":
            span.set_status(Status(StatusCode.ERROR, result.stop_reason))


def _fail(span: Span, error: Exception) -> None:
    span.set_attribute("error.type", type(error).__name__)
    span.set_status(Status(StatusCode.ERROR, type(error).__name__))
