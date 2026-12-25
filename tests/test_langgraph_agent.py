"""The LangGraph loop: the same contract as the hand-built one, plus check_status in the graph.

LangChain's own Bedrock model runs here; only boto3's client under it is a fake. So these tests
also cover how LangGraph's messages reach Bedrock.
"""

import copy
import json
import subprocess
import sys

import pytest
from agent_from_scratch.manual.loop import run_agent
from agent_from_scratch.shared.tools import Tool
from botocore.exceptions import ClientError
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from common.fresh_status import LOOK_IT_UP, NOT_CHECKED
from langgraph_agent.graph import build_graph
from langgraph_agent.run import MAX_TURNS, run_graph
from scratch_agent.loops import UnknownLoopError, load_loop
from scratch_agent.telemetry import Pseudonymizer, Telemetry

MODEL = "global.amazon.nova-2-lite-v1:0"
HISTORY = [
    {"role": "user", "content": "Where is my order 124?"},
    {"role": "assistant", "content": "It is processing."},
]
QUESTION = "Sorry, what's its status?"
STALE = "Your order 124 is processing."
FRESH = "Your order 124 has been shipped."
PARAMETERS = {
    "type": "object",
    "properties": {"orderId": {"type": "string"}},
    "required": ["orderId"],
}
SCHEMA = {
    "type": "function",
    "function": {
        "name": "orders___get_order",
        "description": "Look an order up",
        "parameters": PARAMETERS,
    },
}


def found(orderId):  # noqa: N803 - the Gateway's argument name
    return json.dumps({"ok": True, "order": {"orderId": orderId, "status": "shipped"}})


def bedrock_reply(content, stop):
    return {
        "ResponseMetadata": {"HTTPStatusCode": 200, "HTTPHeaders": {}},
        "output": {"message": {"role": "assistant", "content": content}},
        "stopReason": stop,
        "usage": {"inputTokens": 100, "outputTokens": 10, "totalTokens": 110},
        "metrics": {"latencyMs": 1},
    }


def says(text, stop="end_turn"):
    return bedrock_reply([{"text": text}], stop)


def calls(*order_ids, name="orders___get_order", key="orderId"):
    blocks = [
        {"toolUse": {"toolUseId": f"t{n}-{i}", "name": name, "input": {key: i}}}
        for n, i in enumerate(order_ids)
    ]
    return bedrock_reply(blocks, "tool_use")


class FakeBedrock:
    """boto3's bedrock-runtime client: gives the replies in order, records the requests."""

    def __init__(self, *replies):
        self.replies, self.requests = list(replies), []

    def converse(self, **request):
        self.requests.append(json.loads(json.dumps(request)))
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return copy.deepcopy(reply)  # LangChain takes the reply apart

    def texts(self, request):
        """Every text the model was sent in one request, in order."""
        return [
            block["text"]
            for message in self.requests[request]["messages"]
            for block in message["content"]
            if "text" in block
        ]


@pytest.fixture
def exporter():
    return InMemorySpanExporter()


@pytest.fixture
def ask(exporter):
    """Run the graph on scripted Bedrock replies. Returns the result and the fake client."""
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    telemetry = Telemetry(provider.get_tracer("test"), Pseudonymizer(b"k" * 64), "langgraph")

    def ask(*replies, tool=found, history=HISTORY):
        client = FakeBedrock(*replies)
        loop, model = load_loop("langgraph", client, MODEL, telemetry)
        tools = {"orders___get_order": Tool(tool, SCHEMA)}
        return loop(QUESTION, model, tools, system_prompt="Rules.", history=history), client

    return ask


class TestLoop:
    def test_looks_the_order_up_then_answers(self, ask):
        result, client = ask(calls("124"), says(FRESH))
        assert (result.answer, result.stop_reason, result.turns) == (FRESH, "answered", 2)
        assert (result.input_tokens, result.output_tokens) == (200, 20)
        (call,) = result.tool_calls
        assert (call.name, call.arguments) == ("orders___get_order", {"orderId": "124"})
        assert (call.result, call.failed) == (found("124"), False)

        first = client.requests[0]
        assert first["system"] == [{"text": "Rules."}]
        assert client.texts(0) == ["Where is my order 124?", "It is processing.", QUESTION]
        (tool,) = first["toolConfig"]["tools"]
        assert tool["toolSpec"]["name"] == "orders___get_order"
        assert tool["toolSpec"]["description"] == "Look an order up"
        assert tool["toolSpec"]["inputSchema"]["json"]["required"] == ["orderId"]
        assert first["inferenceConfig"] == {"maxTokens": 1024, "temperature": 0}

    def test_calls_of_every_turn_are_kept(self, ask):
        result, _ = ask(calls("1", "2"), calls("3"), says(FRESH))
        assert [c.arguments["orderId"] for c in result.tool_calls] == ["1", "2", "3"]

    def test_an_unknown_tool_goes_back_to_the_model_as_an_error(self, ask):
        result, client = ask(calls("124", name="get_ordr"), says("Which order?"))
        assert "get_ordr" in str(client.requests[1]["messages"][-1])
        assert result.tool_calls[0].failed and result.answer == "Which order?"

    def test_a_tool_that_raises_is_a_failed_call_not_a_crash(self, ask):
        def down(orderId):  # noqa: N803
            raise RuntimeError("down")

        result, _ = ask(calls("124"), says("I couldn't check it."), tool=down)
        assert result.tool_calls[0].failed and result.answer == "I couldn't check it."

    def test_a_model_that_never_answers_stops_at_the_turn_limit(self, ask):
        result, _ = ask(*[calls("124")] * 50)
        assert (result.stop_reason, result.answer) == ("max_turns", None)
        assert MAX_TURNS <= result.turns <= MAX_TURNS + 1

    def test_a_failed_model_call_keeps_what_the_run_did_so_far(self, ask):
        throttled = ClientError({"Error": {"Code": "ThrottlingException"}}, "Converse")
        result, _ = ask(calls("124"), throttled)
        assert (result.stop_reason, result.answer) == ("llm_error", None)
        assert "ThrottlingException" in result.error
        assert (len(result.tool_calls), result.turns, result.input_tokens) == (1, 1, 100)

    def test_an_answer_cut_in_the_middle_is_an_error(self, ask):
        result, _ = ask(says("Your order 124 is", stop="max_tokens"))
        assert (result.stop_reason, result.answer) == ("llm_error", None)


class TestCheckStatus:
    def test_a_status_from_memory_sends_the_model_back_inside_the_same_run(self, ask):
        result, client = ask(says(STALE), calls("124"), says(FRESH))
        assert (result.answer, len(result.tool_calls)) == (FRESH, 1)
        # The answer that was taken out still cost a turn and tokens.
        assert (result.turns, result.input_tokens) == (3, 300)
        # The model is told to look the order up, and never sees its own unchecked answer.
        assert LOOK_IT_UP.strip() in client.texts(1)[-1]
        assert STALE not in str(client.requests[1:])

    def test_ignoring_that_too_gets_the_answer_replaced(self, ask):
        result, client = ask(says(STALE), says(STALE))
        assert result.answer == NOT_CHECKED
        assert (result.turns, len(client.requests)) == (2, 2)

    def test_no_such_order_is_not_a_checked_status(self, ask):
        def missing(orderId):  # noqa: N803
            return json.dumps({"ok": False, "error": "No order 124 found for this user"})

        result, _ = ask(calls("124"), says(STALE), says(STALE), tool=missing)
        assert result.answer == NOT_CHECKED

    def test_an_answer_without_a_status_goes_straight_out(self, ask):
        result, client = ask(says("Which order do you mean?"))
        assert result.answer == "Which order do you mean?" and len(client.requests) == 1


class TestTraces:
    def test_one_span_per_model_call_with_its_tokens_and_no_text(self, ask, exporter):
        ask(calls("124"), says(FRESH))
        spans = exporter.get_finished_spans()
        assert [s.name for s in spans] == [f"chat {MODEL}"] * 2
        assert spans[0].attributes["gen_ai.usage.input_tokens"] == 100
        assert spans[0].attributes["app.requested_tools"] == ("orders___get_order",)
        recorded = str([(dict(s.attributes), s.events) for s in spans])
        assert "124" not in recorded and "shipped" not in recorded

    def test_a_failed_call_records_the_error_type_only(self, ask, exporter):
        ask(ClientError({"Error": {"Code": "X", "Message": "secret 124"}}, "Converse"))
        (span,) = exporter.get_finished_spans()
        assert span.attributes["error.type"] == "LLMError"
        assert "secret" not in str(span.to_json())


def test_the_graph_has_the_edges_the_docs_draw():
    class NoModel:
        def bind_tools(self, tools): ...

    drawn = {(e.source, e.target) for e in build_graph(NoModel(), [], "").get_graph().edges}
    assert drawn == {
        ("__start__", "model"),
        ("model", "tools"),
        ("tools", "model"),
        ("model", "check_status"),
        ("check_status", "model"),
        ("check_status", "__end__"),
    }


class TestLoadLoop:
    def test_each_name_gives_its_loop(self, exporter):
        telemetry = Telemetry(TracerProvider().get_tracer("t"), Pseudonymizer(b"k" * 64), "x")
        assert load_loop("hand-built", FakeBedrock(), MODEL, telemetry)[0] is run_agent
        assert load_loop("langgraph", FakeBedrock(), MODEL, telemetry)[0] is run_graph

    def test_an_unknown_name_stops_start_up(self):
        with pytest.raises(UnknownLoopError, match="got 'strands'"):
            load_loop("strands", None, MODEL, None)


def test_runs_without_the_package_the_zip_leaves_out():
    # scripts/package_agent.py leaves numpy out. A new process: here it may be loaded already.
    code = (
        "import sys; sys.modules['numpy'] = None; sys.path.insert(0, 'src');"
        "import langgraph_agent.run; from langgraph_agent.model import bedrock_model;"
        "bedrock_model(object(), 'global.amazon.nova-2-lite-v1:0', None)"
    )
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)  # noqa: S603
    assert result.returncode == 0, result.stderr
