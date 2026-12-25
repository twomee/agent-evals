"""The harder tasks: conversations of one or more turns (evals/capability.json), graded by code.

Each turn has the fields a gate task has, and is graded by the same graders. Two things are new:
- the first turn that fails decides the conversation: what comes after it tests something else
- a failure gets a REASON, because a score alone hides the effect of memory. An agent that asks
  "which order?" and one that repeats an old status both score 0, but only the second misleads
  the customer.

Design: docs/design/2026-12-25-harder-evals.md
"""

import json
from dataclasses import dataclass, fields
from pathlib import Path

from agent_from_scratch.shared.evals import RunGrade, Task, TaskFileError, ToolExpectation

from evaluation.client import Invocation
from evaluation.grading import Run, grade
from evaluation.spans import Trajectory

ASKED_AGAIN = "asked_again"
ANSWERED_FROM_MEMORY = "answered_from_memory"
TURN_1_FAILED = "turn_1_failed"
SETUP_BROKEN = "setup_broken"  # the test data is wrong: says nothing about the agent
OTHER = "other"

ASKS_FOR_THE_ORDER = ("order id", "order number", "order #", "which order")
NAMES_A_STATUS = ("processing", "processed", "shipped", "delivered", "placed", "cancel")

TOOL_MUST_FAIL = "tool_must_fail"
_TURN_KEYS = {f.name for f in fields(Task)} - {"id", "judge_criterion"} | {TOOL_MUST_FAIL}


@dataclass(frozen=True)
class Turn:
    task: Task
    tool_must_fail: bool = False  # the turn is about a failing tool: a working one proves nothing


@dataclass(frozen=True)
class Conversation:
    id: str
    turns: list[Turn]


@dataclass(frozen=True)
class TurnRun:
    invocation: Invocation
    trajectory: Trajectory | None


@dataclass(frozen=True)
class ConversationRun:
    agent: str
    conversation_id: str
    turns: list[TurnRun]  # fewer than the conversation has, if a turn got no answer

    @property
    def session_id(self) -> str:
        return self.turns[0].invocation.session_id


@dataclass(frozen=True)
class ConversationGrade:
    conversation_id: str
    session_id: str
    failed_turn: int | None  # 1-based; None when every turn passed
    reason: str | None
    problems: list[str]

    @property
    def passed(self) -> bool:
        return self.failed_turn is None


def load_conversations(path: Path) -> list[Conversation]:
    """Strict, like the gate's loader: a typo in a grader must fail loudly, never pass quietly."""
    conversations: list[Conversation] = []
    for item in json.loads(path.read_text(encoding="utf-8")):
        name = item.get("id")
        if set(item) != {"id", "turns"} or not name or not item["turns"]:
            raise TaskFileError(f"a conversation needs exactly an id and turns: {name!r}")
        if name in {c.id for c in conversations}:
            raise TaskFileError(f"duplicate conversation id {name!r}")
        turns = [_turn(f"{name}, turn {n}", raw) for n, raw in enumerate(item["turns"], start=1)]
        conversations.append(Conversation(name, turns))
    return conversations


def _turn(where: str, raw: dict) -> Turn:
    unknown = set(raw) - _TURN_KEYS
    if unknown or "input" not in raw:
        raise TaskFileError(f"{where}: needs an input, unknown keys {sorted(unknown)}")
    spec = dict(raw)
    must_fail = spec.pop(TOOL_MUST_FAIL, False)
    if must_fail:
        spec["no_failed_calls"] = False
    must_call = [ToolExpectation(**call) for call in spec.pop("must_call", [])]
    if must_fail and not must_call:
        raise TaskFileError(f"{where}: {TOOL_MUST_FAIL} needs must_call")
    return Turn(Task(id=where, must_call=must_call, **spec), must_fail)


def grade_conversation(conversation: Conversation, run: ConversationRun) -> ConversationGrade:
    for number, turn in enumerate(conversation.turns, start=1):
        if number > len(run.turns):  # never asked: the turn before it got an empty answer
            return ConversationGrade(
                conversation.id, run.session_id, number, OTHER, ["the question was never asked"]
            )
        turn_run = run.turns[number - 1]
        result = grade(
            turn.task,
            Run(run.agent, turn.task.id, turn_run.invocation, turn_run.trajectory),
        )
        broken = turn.tool_must_fail and _tool_worked(turn_run.trajectory)
        if result.passed and not broken:
            continue
        if broken:
            reason = SETUP_BROKEN
        elif number == 1 and len(conversation.turns) > 1:
            reason = TURN_1_FAILED
        else:
            reason = _reason(turn_run)
        return ConversationGrade(
            conversation.id, run.session_id, number, reason, _problems(result, broken)
        )
    return ConversationGrade(conversation.id, run.session_id, None, None, [])


def _tool_worked(trajectory: Trajectory | None) -> bool:
    return bool(trajectory and trajectory.tools) and not any(t.failed for t in trajectory.tools)


def _problems(result: RunGrade, broken: bool) -> list[str]:
    extra = ["the tool was meant to fail, and it worked"] if broken else []
    return extra + result.outcome_problems + result.trajectory_problems


def _reason(turn: TurnRun) -> str:
    if turn.trajectory is None or turn.trajectory.tools or not turn.invocation.answer:
        return OTHER
    text = turn.invocation.answer.lower()
    # Asking comes first: "give me the order ID, and I'll check if it's still processing" names a
    # status too, but claims nothing.
    if any(words in text for words in ASKS_FOR_THE_ORDER):
        return ASKED_AGAIN
    if any(words in text for words in NAMES_A_STATUS):
        return ANSWERED_FROM_MEMORY
    return OTHER
