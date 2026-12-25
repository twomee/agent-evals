"""Step 4: the hand-built agent's spans. What they contain, how they nest, what never gets in."""

import hashlib
import json
from contextlib import nullcontext

import boto3
import pytest
from agent_from_scratch.manual.llm import LLMError
from agent_from_scratch.shared.tools import Tool
from moto import mock_aws
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode

from scratch_agent.support import Session, answer
from scratch_agent.telemetry import (
    Pseudonymizer,
    Telemetry,
    TelemetryConfigError,
    load_hmac_key,
)

KEY = b"k" * 64
MODEL = "global.m"
QUESTION = "Where is my order 123? My name is Alice Cohen"
ORDER_DATA = '{"ok":true,"order":{"orderId":"123","status":"shipped to 7 Herzl St"}}'
ANSWER = "Your order 123 has shipped to 7 Herzl St."
PERSONAL_IN_ERROR = "Herzl St in the exception message"
SCHEMA = {"type": "function", "function": {"name": "orders___get_order", "parameters": {}}}


# ---------------------------------------------------------------- fakes
class Toolbox:
    def __init__(self, fn):
        self._tools = {"orders___get_order": Tool(fn, SCHEMA)}

    def tools(self):
        return self._tools


class Store:
    def load(self, user_id, session_id):
        return []

    def save_turn(self, user_id, session_id, question, answer):
        pass


def calls_get_order(order_id):
    call = {"function": {"name": "orders___get_order", "arguments": {"orderId": order_id}}}
    message = {"role": "assistant", "content": "", "tool_calls": [call]}
    return {"message": message, "prompt_eval_count": 1100, "eval_count": 30}


def says(text):
    return {
        "message": {"role": "assistant", "content": text},
        "prompt_eval_count": 1180,
        "eval_count": 15,
    }


def scripted(*replies):
    queue = list(replies)

    def llm(messages, schemas):
        item = queue.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    return llm


@pytest.fixture
def exporter():
    return InMemorySpanExporter()


@pytest.fixture
def telemetry(exporter):
    # Our own provider, not the global one: each test sees only its own spans.
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    return Telemetry(provider.get_tracer("test"), Pseudonymizer(KEY), "hand-built")


def run(telemetry, llm, tool_fn=lambda orderId: ORDER_DATA, user_id="sub-alice"):
    traced = telemetry.traced_llm(llm, MODEL)
    session = Session(Store(), user_id, "session-1")
    return answer(
        {"prompt": QUESTION},
        lambda: nullcontext(Toolbox(tool_fn)),
        traced,
        session=session,
        telemetry=telemetry,
        sleep=lambda seconds: None,
    )


def by_name(exporter):
    return {span.name: span for span in exporter.get_finished_spans()}


def everything_recorded(exporter) -> str:
    """Every name, attribute, event and status text of every span, as one string."""
    parts = []
    for span in exporter.get_finished_spans():
        parts.append(span.name)
        parts.append(json.dumps(dict(span.attributes), default=str))
        parts.append(span.status.description or "")
        for event in span.events:
            parts.append(event.name + json.dumps(dict(event.attributes or {}), default=str))
    return "\n".join(parts)


# ---------------------------------------------------------------- the pseudonymizer
class TestPseudonymizer:
    def test_same_id_same_value_so_traces_can_be_grouped(self):
        assert Pseudonymizer(KEY)("123") == Pseudonymizer(KEY)("123")

    def test_different_ids_differ(self):
        assert Pseudonymizer(KEY)("123") != Pseudonymizer(KEY)("124")

    def test_a_different_key_gives_different_values(self):
        assert Pseudonymizer(KEY)("123") != Pseudonymizer(b"j" * 64)("123")

    def test_not_a_plain_hash_that_anyone_could_recompute(self):
        # Order ids are a small space: a keyless hash is reversed by hashing every candidate.
        assert Pseudonymizer(KEY)("123") not in hashlib.sha256(b"123").hexdigest()

    def test_short_fixed_size_value(self):
        assert len(Pseudonymizer(KEY)("123")) == 32

    def test_a_weak_key_is_refused(self):
        with pytest.raises(TelemetryConfigError):
            Pseudonymizer(b"short")


class TestLoadKey:
    @pytest.fixture(autouse=True)
    def fake_aws(self, monkeypatch):
        monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
        monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")

    def test_reads_the_secret(self):
        with mock_aws():
            client = boto3.client("secretsmanager", region_name="eu-central-1")
            client.create_secret(Name="trace-key", SecretString="x" * 64)
            assert load_hmac_key(client, "trace-key") == b"x" * 64

    def test_a_missing_secret_stops_start_up_with_the_code_only(self):
        with mock_aws():
            client = boto3.client("secretsmanager", region_name="eu-central-1")
            with pytest.raises(TelemetryConfigError, match="ResourceNotFoundException"):
                load_hmac_key(client, "trace-key")


# ---------------------------------------------------------------- the span tree
class TestSpans:
    def test_one_agent_span_with_a_chat_per_model_call_and_a_tool_span(self, telemetry, exporter):
        reply = run(telemetry, scripted(calls_get_order("123"), says(ANSWER)))
        assert reply.status == 200
        names = sorted(span.name for span in exporter.get_finished_spans())
        assert names == [
            "chat global.m",
            "chat global.m",
            "execute_tool orders___get_order",
            "invoke_agent hand-built",
        ]

    def test_model_and_tool_spans_are_children_of_the_agent_span(self, telemetry, exporter):
        run(telemetry, scripted(calls_get_order("123"), says(ANSWER)))
        spans = exporter.get_finished_spans()
        agent = next(s for s in spans if s.name.startswith("invoke_agent"))
        assert agent.parent is None  # the root here; in the Runtime, under POST /invocations
        for span in spans:
            if span is not agent:
                assert span.parent.span_id == agent.context.span_id, span.name
                assert span.context.trace_id == agent.context.trace_id

    def test_spans_opened_inside_a_call_nest_under_ours(self, telemetry, exporter):
        # What botocore (Converse) and the MCP client do: open a span while ours is active.
        tracer = telemetry.tracer

        def llm(messages, schemas):
            with tracer.start_as_current_span("Bedrock Runtime.Converse"):
                return says(ANSWER)

        run(telemetry, llm)
        spans = by_name(exporter)
        assert spans["Bedrock Runtime.Converse"].parent.span_id == (
            spans["chat global.m"].context.span_id
        )

    def test_token_counts_per_call_and_per_run(self, telemetry, exporter):
        run(telemetry, scripted(calls_get_order("123"), says(ANSWER)))
        chats = [s for s in exporter.get_finished_spans() if s.name.startswith("chat")]
        assert [c.attributes["gen_ai.usage.input_tokens"] for c in chats] == [1100, 1180]
        agent = by_name(exporter)["invoke_agent hand-built"]
        assert agent.attributes["gen_ai.usage.input_tokens"] == 2280
        assert agent.attributes["gen_ai.usage.output_tokens"] == 45

    def test_the_agent_span_holds_the_outcome(self, telemetry, exporter):
        run(telemetry, scripted(calls_get_order("123"), says(ANSWER)))
        agent = by_name(exporter)["invoke_agent hand-built"].attributes
        assert agent["app.stop_reason"] == "answered"
        assert agent["app.turns"] == 2
        assert agent["app.tool_calls"] == 1
        assert agent["session.id"] == "session-1"

    def test_the_model_span_names_requested_tools_not_their_arguments(self, telemetry, exporter):
        run(telemetry, scripted(calls_get_order("123"), says(ANSWER)))
        first_chat = next(s for s in exporter.get_finished_spans() if s.name.startswith("chat"))
        assert first_chat.attributes["app.requested_tools"] == ("orders___get_order",)


# ---------------------------------------------------------------- privacy
class TestPrivacy:
    def test_no_question_tool_result_or_answer_on_any_span(self, telemetry, exporter):
        run(telemetry, scripted(calls_get_order("123"), says(ANSWER)))
        recorded = everything_recorded(exporter)
        for text in ("Alice", "Herzl", "shipped", "Where is my order"):
            assert text not in recorded

    def test_the_user_and_the_order_id_are_pseudonymized(self, telemetry, exporter):
        run(telemetry, scripted(calls_get_order("123"), says(ANSWER)))
        spans = by_name(exporter)
        pseudonymize = Pseudonymizer(KEY)
        assert spans["invoke_agent hand-built"].attributes["user.id"] == pseudonymize("sub-alice")
        tool = spans["execute_tool orders___get_order"].attributes
        assert tool["app.tool.arg.orderId"] == pseudonymize("123")
        assert "sub-alice" not in everything_recorded(exporter)

    def test_the_wrong_order_id_bug_is_still_visible(self, telemetry, exporter):
        # The reason to record the argument at all: the model asked for 132, the user meant 123.
        run(telemetry, scripted(calls_get_order("132"), says(ANSWER)))
        tool = by_name(exporter)["execute_tool orders___get_order"].attributes
        assert tool["app.tool.arg.orderId"] != Pseudonymizer(KEY)("123")
        assert tool["app.tool.arg.orderId"] == Pseudonymizer(KEY)("132")

    def test_a_failing_tool_records_the_error_type_not_its_message(self, telemetry, exporter):
        def broken(orderId):
            raise RuntimeError(PERSONAL_IN_ERROR)

        run(
            telemetry,
            scripted(calls_get_order("123"), says("I could not check it.")),
            tool_fn=broken,
        )
        tool = by_name(exporter)["execute_tool orders___get_order"]
        assert tool.status.status_code == StatusCode.ERROR
        assert tool.attributes["error.type"] == "RuntimeError"
        assert "Herzl" not in everything_recorded(exporter)

    def test_a_failing_model_call_records_the_error_type_not_its_message(self, telemetry, exporter):
        reply = run(telemetry, scripted(LLMError(PERSONAL_IN_ERROR)))
        assert reply.status == 503
        chat = by_name(exporter)["chat global.m"]
        assert chat.status.status_code == StatusCode.ERROR
        assert chat.attributes["error.type"] == "LLMError"
        assert by_name(exporter)["invoke_agent hand-built"].status.status_code == StatusCode.ERROR
        assert "Herzl" not in everything_recorded(exporter)


def test_without_telemetry_the_agent_runs_unchanged(exporter):
    reply = answer(
        {"prompt": QUESTION},
        lambda: nullcontext(Toolbox(lambda orderId: ORDER_DATA)),
        scripted(calls_get_order("123"), says(ANSWER)),
        sleep=lambda seconds: None,
    )
    assert reply.status == 200
    assert exporter.get_finished_spans() == ()
