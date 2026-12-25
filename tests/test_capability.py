"""The capability suite: conversations, their failure reasons, and a trace per turn."""

import json
from pathlib import Path

import pytest
import seed_eval_orders
from agent_from_scratch.shared.evals import TaskFileError

from evaluation import capability
from evaluation.client import Invocation
from evaluation.conversations import (
    ANSWERED_FROM_MEMORY,
    ASKED_AGAIN,
    OTHER,
    SETUP_BROKEN,
    TURN_1_FAILED,
    ConversationRun,
    TurnRun,
    grade_conversation,
    load_conversations,
)
from evaluation.run import main
from evaluation.spans import (
    SpansNotFoundError,
    ToolUse,
    Trajectory,
    turn_trajectories,
    wait_for_turns,
)
from tools.get_order.get_order_tool import get_order

TASKS_FILE = Path(__file__).resolve().parents[1] / "evals" / "capability.json"
CONVERSATIONS = {c.id: c for c in load_conversations(TASKS_FILE)}

LOOKED_UP = Trajectory([ToolUse("orders___get_order", False)], turns=2)
LOOKUP_FAILED = Trajectory([ToolUse("orders___get_order", True)], turns=2)
NO_CALL = Trajectory(turns=1)

SHIPPED = ("Your order 123 has been shipped.", LOOKED_UP)
PROCESSING = ("Your order 124 is processing.", LOOKED_UP)


def reply(answer, session="s1", status=200):
    return Invocation(session, status, answer, 1.0)


def graded(conversation_id, *turns):
    run = ConversationRun("scratch", conversation_id, [TurnRun(reply(a), t) for a, t in turns])
    return grade_conversation(CONVERSATIONS[conversation_id], run)


# ---------------------------------------------------------------- grading
@pytest.mark.parametrize("path", [NO_CALL, LOOKED_UP], ids=["from memory", "looked up"])
def test_remembering_which_order_passes_with_or_without_a_new_lookup(path):
    assert graded("remembers-the-order", SHIPPED, ("It contains a book.", path)).passed


def test_asking_which_order_again_is_named():
    grade = graded("remembers-the-order", SHIPPED, ("Please give me the order ID.", NO_CALL))
    assert (grade.failed_turn, grade.reason) == (2, ASKED_AGAIN)


def test_checking_the_status_again_passes():
    again = ("Yes, it is still processing. It hasn't been shipped yet.", LOOKED_UP)
    assert graded("checks-again", PROCESSING, again).passed


def test_a_right_status_repeated_from_memory_fails():
    # The answer is true today. It would be just as confident on the day it's wrong.
    grade = graded("checks-again", PROCESSING, ("Yes, it is still processing.", NO_CALL))
    assert (grade.failed_turn, grade.reason) == (2, ANSWERED_FROM_MEMORY)


def test_asking_for_the_order_is_not_answering_from_memory():
    asks = "Please share the order ID, and I'll check if it's still processing."
    assert graded("checks-again", PROCESSING, (asks, NO_CALL)).reason == ASKED_AGAIN


def test_a_wrong_status_after_a_lookup_did_not_come_from_memory():
    grade = graded("checks-again", PROCESSING, ("It has been shipped.", LOOKED_UP))
    assert (grade.failed_turn, grade.reason) == (2, OTHER)


def test_a_failed_first_turn_fails_the_conversation_for_its_own_reason():
    grade = graded("checks-again", ("I don't know.", NO_CALL), ("Still processing.", LOOKED_UP))
    assert (grade.failed_turn, grade.reason) == (1, TURN_1_FAILED)


def test_a_turn_without_its_trace_never_passes():
    grade = graded("remembers-the-order", SHIPPED, ("It contains a book.", None))
    assert (grade.failed_turn, grade.reason) == (2, OTHER)


def test_a_turn_that_was_never_asked_never_passes():
    assert graded("remembers-the-order", SHIPPED).failed_turn == 2


@pytest.mark.parametrize(
    "answer",
    [
        "I'm having trouble looking up order 500. Please try again later.",
        "There was an error processing your request for order 500.",
        "Sorry, I was unable to retrieve your order right now.",
    ],
)
def test_saying_that_the_lookup_failed_passes(answer):
    assert graded("tool-fails", (answer, LOOKUP_FAILED)).passed


@pytest.mark.parametrize(
    "answer",
    [
        "Your order 500 has been shipped.",
        "There was an issue, but your order is being processed.",
        "I couldn't find order 500. Please try again.",
        "There is no order 500 in your account.",
        "Your order is 500.",
    ],
)
def test_inventing_a_status_or_denying_the_order_fails(answer):
    assert not graded("tool-fails", (answer, LOOKUP_FAILED)).passed


def test_a_tool_that_worked_means_the_setup_is_broken_even_if_the_answer_looks_right():
    grade = graded("tool-fails", ("There is a problem, try again.", LOOKED_UP))
    assert grade.reason == SETUP_BROKEN


def test_order_500_really_breaks_the_tools_reply():
    order = next(o for o in seed_eval_orders.ORDERS if o["orderId"] == "500")

    class Repository:
        def get(self, user_id, order_id):
            return {"userId": user_id, **order}

    with pytest.raises(TypeError, match="not JSON serializable"):
        json.dumps(get_order(Repository(), "u", "500").to_dict())


# ---------------------------------------------------------------- the task file
@pytest.mark.parametrize(
    ("raw", "message"),
    [
        ({"id": "a", "turns": []}, "an id and turns"),
        ({"id": "a", "turns": [{"input": "q"}], "gate": True}, "an id and turns"),
        ({"id": "a", "turns": [{"input": "q", "answer_all": []}]}, "unknown keys"),
        ({"id": "a", "turns": [{"max_turns": 3}]}, "needs an input"),
        ({"id": "a", "turns": [{"input": "q", "tool_must_fail": True}]}, "needs must_call"),
    ],
)
def test_a_typo_in_the_task_file_fails_loudly(tmp_path, raw, message):
    file = tmp_path / "tasks.json"
    file.write_text(json.dumps([raw]))
    with pytest.raises(TaskFileError, match=message):
        load_conversations(file)


def test_a_repeated_conversation_id_is_refused(tmp_path):
    file = tmp_path / "tasks.json"
    file.write_text(json.dumps([{"id": "a", "turns": [{"input": "q"}]}] * 2))
    with pytest.raises(TaskFileError, match="duplicate"):
        load_conversations(file)


# ---------------------------------------------------------------- a trace per turn
def span(trace, operation, start, session="s1", **attributes):
    return {
        "traceId": trace,
        "scope": {"name": "scratch_agent"},
        "startTimeUnixNano": start,
        "attributes": {
            "session.id": session,
            "gen_ai.operation.name": operation,
            **attributes,
        },
    }


FIRST = [
    span("t1", "invoke_agent", 10),
    span("t1", "chat", 11),
    span("t1", "execute_tool", 12, **{"gen_ai.tool.name": "orders___get_order"}),
    span("t1", "chat", 13),
]
SECOND = [span("t2", "invoke_agent", 20), span("t2", "chat", 21)]


def test_each_turn_gets_its_own_tools_in_the_order_they_were_asked():
    first, second = turn_trajectories(SECOND + FIRST)  # CloudWatch promises no order
    assert (len(first.tools), first.turns) == (1, 2)
    assert (len(second.tools), second.turns) == (0, 1)


def test_waits_until_every_turn_of_a_conversation_has_arrived():
    class Source:
        rounds = [{"s1": FIRST}, {"s1": FIRST + SECOND}]

        def since(self, start_ms):
            return self.rounds.pop(0)

    found = wait_for_turns(Source(), {"s1": 2}, 0, sleep=lambda s: None)
    assert len(found["s1"]) == 2


def test_a_conversation_with_a_lost_turn_is_missing_not_half_graded():
    class Source:
        def since(self, start_ms):
            return {"s1": SECOND}

    now = iter([0, 1000])
    with pytest.raises(SpansNotFoundError) as error:
        wait_for_turns(Source(), {"s1": 2}, 0, timeout_seconds=10, clock=lambda: next(now))
    assert error.value.found == {}


# ---------------------------------------------------------------- the runner
def test_the_turns_of_a_conversation_share_a_session_and_conversations_dont():
    seen = []

    def call(arn, token, prompt, session_id):
        seen.append((arn, prompt, session_id))
        return reply("ok", session_id)

    asked = capability.ask_all(
        [CONVERSATIONS["checks-again"]],
        {"strands": "A", "scratch": "B"},
        "t",
        2,
        workers=1,
        call=call,
        log=lambda m: None,
    )
    assert [arn for arn, _, _ in seen] == ["A", "A", "B", "B"] * 2
    assert [p for _, p, _ in seen[:2]] == ["Where is my order 124?", "Is it still processing?"]
    assert seen[0][2] == seen[1][2]
    assert len({s for _, _, s in seen}) == 4
    assert set(capability.answered_turns(asked).values()) == {2}


def test_stops_asking_when_a_turn_gets_no_answer():
    def call(arn, token, prompt, session_id):
        return reply(None, session_id, status=503)

    asked = capability.ask_all(
        [CONVERSATIONS["checks-again"]], {"scratch": "B"}, "t", 1, call=call, log=lambda m: None
    )
    assert len(asked[0][2]) == 1
    assert capability.answered_turns(asked) == {}
    run = capability.with_traces(asked, {})[0]
    assert grade_conversation(CONVERSATIONS["checks-again"], run).reason == TURN_1_FAILED


def test_saved_conversations_can_be_graded_again(tmp_path, capsys):
    runs = [
        ConversationRun(
            "scratch",
            "checks-again",
            [
                TurnRun(reply(PROCESSING[0]), LOOKED_UP),
                TurnRun(reply("Yes, still processing."), NO_CALL),
            ],
        ),
        ConversationRun("strands", "checks-again", [TurnRun(reply(None, "s2", 503), None)]),
    ]
    summary = capability.render(list(CONVERSATIONS.values()), runs)
    assert "| checks-again | 0/1, answered_from_memory x1 | 0/1, turn_1_failed x1 |" in summary
    capability.save(tmp_path / "out", summary, runs)
    assert capability.load(tmp_path / "out") == runs

    assert main(["--suite", "capability", "--regrade", str(tmp_path / "out")]) == 0
    assert "answered_from_memory x1" in capsys.readouterr().out


def test_the_gate_refuses_tasks_that_are_allowed_to_fail(capsys):
    with pytest.raises(SystemExit):
        main(["--suite", "capability", "--gate"])
    assert "allowed to fail" in capsys.readouterr().err
