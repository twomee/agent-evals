"""The LangGraph loop: the same contract as the hand-built one, plus check_status in the graph."""

import json

import pytest
from agent_from_scratch.manual.llm import LLMError
from agent_from_scratch.manual.loop import run_agent
from agent_from_scratch.shared.tools import Tool

from common.fresh_status import LOOK_IT_UP, NOT_CHECKED
from langgraph_agent.graph import MAX_TURNS, build_graph, run_graph
from scratch_agent.loops import UnknownLoopError, load_loop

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
SCHEMA = {"type": "function", "function": {"name": "orders___get_order", "parameters": PARAMETERS}}


def found(orderId):  # noqa: N803 - the Gateway's argument name
    return json.dumps({"ok": True, "order": {"orderId": orderId, "status": "shipped"}})


def says(text):
    message = {"role": "assistant", "content": text}
    return {"message": message, "prompt_eval_count": 100, "eval_count": 10}


def calls(*order_ids, name="orders___get_order", key="orderId"):
    message = {
        "role": "assistant",
        "content": "",
        "tool_calls": [{"function": {"name": name, "arguments": {key: i}}} for i in order_ids],
    }
    return {"message": message, "prompt_eval_count": 100, "eval_count": 10}


def ask(*replies, tool=found, history=HISTORY):
    """Run the graph on a scripted model. Returns the result and what the model was sent."""
    left, requests = list(replies), []

    def llm(messages, schemas):
        requests.append([m.get("content") for m in messages])
        assert schemas == [SCHEMA]
        reply = left.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    tools = {"orders___get_order": Tool(tool, SCHEMA)}
    return run_graph(QUESTION, llm, tools, system_prompt="Rules.", history=history), requests


class TestLoop:
    def test_looks_the_order_up_then_answers(self):
        result, requests = ask(calls("124"), says(FRESH))
        assert (result.answer, result.stop_reason, result.turns) == (FRESH, "answered", 2)
        assert (result.input_tokens, result.output_tokens) == (200, 20)
        (call,) = result.tool_calls
        assert (call.name, call.arguments, call.failed) == (
            "orders___get_order",
            {"orderId": "124"},
            False,
        )
        start = ["Rules.", "Where is my order 124?", "It is processing.", QUESTION]
        assert requests == [start, [*start, "", found("124")]]

    def test_two_calls_in_one_turn_both_run_in_order(self):
        result, _ = ask(calls("1", "2"), says(FRESH))
        assert [c.arguments["orderId"] for c in result.tool_calls] == ["1", "2"]

    def test_calls_of_every_turn_are_kept(self):
        result, _ = ask(calls("1"), calls("2"), says(FRESH))
        assert [c.arguments["orderId"] for c in result.tool_calls] == ["1", "2"]

    @pytest.mark.parametrize(
        ("call", "error"),
        [
            (calls("124", name="get_ordr"), "no tool named 'get_ordr'"),
            (calls("124", key="id"), "invalid arguments"),
        ],
    )
    def test_a_bad_call_goes_back_to_the_model_as_an_error(self, call, error):
        def never(orderId):  # noqa: N803
            pytest.fail("the tool ran")

        result, requests = ask(call, says("Which order?"), tool=never)
        assert error in requests[1][-1]
        assert result.tool_calls[0].failed and result.stop_reason == "answered"

    def test_a_tool_that_raises_is_a_failed_call_not_a_crash(self):
        def down(orderId):  # noqa: N803
            raise RuntimeError("down")

        result, _ = ask(calls("124"), says("I couldn't check it."), tool=down)
        assert result.tool_calls[0].failed and result.answer == "I couldn't check it."

    def test_a_model_that_never_answers_stops_at_the_turn_limit(self):
        result, _ = ask(*[calls("124")] * 50)
        assert (result.stop_reason, result.answer) == ("max_turns", None)
        assert MAX_TURNS <= result.turns <= MAX_TURNS + 1

    def test_a_failed_model_call_keeps_what_the_run_did_so_far(self):
        result, _ = ask(calls("124"), LLMError("Bedrock ThrottlingException"))
        assert (result.stop_reason, result.answer) == ("llm_error", None)
        assert "Throttling" in result.error
        assert (len(result.tool_calls), result.turns, result.input_tokens) == (1, 1, 100)


class TestCheckStatus:
    def test_a_status_from_memory_sends_the_model_back_inside_the_same_run(self):
        result, requests = ask(says(STALE), calls("124"), says(FRESH))
        assert (result.answer, result.turns, len(result.tool_calls)) == (FRESH, 3, 1)
        # The model gets the instruction, and never sees its own unchecked answer.
        assert requests[1][-2:] == [QUESTION, LOOK_IT_UP.strip()]
        assert STALE not in requests[1] + requests[2]

    def test_ignoring_that_too_gets_the_answer_replaced(self):
        result, requests = ask(says(STALE), says(STALE))
        assert result.answer == NOT_CHECKED and len(requests) == 2

    def test_no_such_order_is_not_a_checked_status(self):
        def missing(orderId):  # noqa: N803
            return json.dumps({"ok": False, "error": "No order 124 found for this user"})

        result, _ = ask(calls("124"), says(STALE), says(STALE), tool=missing)
        assert result.answer == NOT_CHECKED

    def test_an_answer_without_a_status_goes_straight_out(self):
        result, requests = ask(says("Which order do you mean?"))
        assert result.answer == "Which order do you mean?" and len(requests) == 1


def test_the_graph_has_the_edges_the_docs_draw():
    drawn = {(e.source, e.target) for e in build_graph(lambda m, s: {}, {}).get_graph().edges}
    assert drawn == {
        ("__start__", "model"),
        ("model", "tools"),
        ("tools", "model"),
        ("model", "check_status"),
        ("check_status", "model"),
        ("check_status", "__end__"),
    }


class TestLoadLoop:
    def test_each_name_gives_its_loop(self):
        assert load_loop("hand-built") is run_agent
        assert load_loop("langgraph") is run_graph

    def test_an_unknown_name_stops_start_up(self):
        with pytest.raises(UnknownLoopError, match="got 'strands'"):
            load_loop("strands")
