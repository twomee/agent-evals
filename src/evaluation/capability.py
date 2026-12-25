"""Run and report the capability suite: what can't the agents do yet?

Outside the gate on purpose: these tasks are allowed to fail. Design and reasons:
docs/design/2026-12-25-harder-evals.md
"""

import json
from collections import Counter
from collections.abc import Callable
from dataclasses import asdict
from functools import partial
from pathlib import Path

from evaluation.client import Invocation, invoke, new_session_id
from evaluation.conversations import (
    Conversation,
    ConversationGrade,
    ConversationRun,
    TurnRun,
    grade_conversation,
)
from evaluation.parallel import DEFAULT_WORKERS, run_in_parallel
from evaluation.spans import ToolUse, Trajectory

# One asked conversation: agent, conversation id, and a reply per turn that was asked.
Asked = tuple[str, str, list[Invocation]]


def ask_all(
    conversations: list[Conversation],
    arns: dict[str, str],
    token: str,
    k: int,
    *,
    workers: int = DEFAULT_WORKERS,
    call: Callable[..., Invocation] = invoke,
    log=print,
) -> list[Asked]:
    """Same order as the gate's runner: agents alternate, so a slow minute hits both. Whole
    conversations run at the same time; the turns inside one always wait for each other."""

    def ask(agent: str, arn: str, conversation: Conversation) -> Asked:
        return agent, conversation.id, _ask(conversation, arn, token, call)

    jobs = [
        partial(ask, agent, arn, conversation)
        for _ in range(k)
        for conversation in conversations
        for agent, arn in arns.items()
    ]

    def show(done: int, result: Asked) -> None:
        agent, conversation_id, replies = result
        log(
            f"[{done}/{len(jobs)}] {agent:8} {conversation_id:22} "
            + " ".join(f"{r.status} {r.seconds:.1f}s" for r in replies)
        )

    return run_in_parallel(jobs, workers, show)


def _ask(conversation: Conversation, arn: str, token: str, call) -> list[Invocation]:
    session_id = new_session_id()  # one per conversation: this is what the agent remembers by
    replies: list[Invocation] = []
    for turn in conversation.turns:
        replies.append(call(arn, token, turn.task.input, session_id))
        if not replies[-1].answer:
            break  # the next question would be about an answer the customer never got
    return replies


def answered_turns(asked: list[Asked]) -> dict[str, int]:
    """Session id -> how many of its turns ran, so must have a trace."""
    counts = {
        replies[0].session_id: sum(r.status == 200 for r in replies) for _, _, replies in asked
    }
    return {session_id: count for session_id, count in counts.items() if count}


def with_traces(
    asked: list[Asked], trajectories: dict[str, list[Trajectory]]
) -> list[ConversationRun]:
    runs = []
    for agent, conversation_id, replies in asked:
        found = trajectories.get(replies[0].session_id, [])
        padded = [*found, *[None] * len(replies)]
        turns = [TurnRun(reply, padded[index]) for index, reply in enumerate(replies)]
        runs.append(ConversationRun(agent, conversation_id, turns))
    return runs


def render(conversations: list[Conversation], runs: list[ConversationRun]) -> str:
    by_id = {c.id: c for c in conversations}
    agents = list(dict.fromkeys(run.agent for run in runs))
    grades = [
        (r.agent, grade_conversation(by_id[r.conversation_id], r))
        for r in runs
        if r.conversation_id in by_id
    ]

    def of(agent: str, conversation_id: str) -> list[ConversationGrade]:
        return [g for a, g in grades if a == agent and g.conversation_id == conversation_id]

    lines = ["# Capability suite (not part of the gate)", ""]
    lines += ["| Task | " + " | ".join(agents) + " |", "|---|" + "---|" * len(agents)]
    for conversation in conversations:
        cells = [_cell(of(agent, conversation.id)) for agent in agents]
        lines.append(f"| {conversation.id} | " + " | ".join(cells) + " |")
    lines += ["", "## Failed conversations", ""]
    lines += [
        f"- {agent} `{g.conversation_id}` turn {g.failed_turn}, {g.reason}, "
        f"session `{g.session_id}`: {'; '.join(g.problems)}"
        for agent, g in grades
        if not g.passed
    ]
    return "\n".join(lines).rstrip() + "\n"


def _cell(grades: list[ConversationGrade]) -> str:
    if not grades:
        return "-"
    score = f"{sum(g.passed for g in grades)}/{len(grades)}"
    reasons = Counter(g.reason for g in grades if not g.passed)
    return score + "".join(f", {reason} x{count}" for reason, count in reasons.most_common())


def save(out: Path, summary: str, runs: list[ConversationRun]) -> None:
    out.mkdir(parents=True)
    (out / "summary.md").write_text(summary, encoding="utf-8")
    lines = [json.dumps(asdict(run)) + "\n" for run in runs]
    (out / "conversations.jsonl").write_text("".join(lines), encoding="utf-8")


def load(results_dir: Path) -> list[ConversationRun]:
    text = (results_dir / "conversations.jsonl").read_text(encoding="utf-8")
    return [_run(json.loads(line)) for line in text.splitlines()]


def _run(raw: dict) -> ConversationRun:
    turns = [
        TurnRun(Invocation(**turn["invocation"]), _trajectory(turn["trajectory"]))
        for turn in raw["turns"]
    ]
    return ConversationRun(raw["agent"], raw["conversation_id"], turns)


def _trajectory(saved: dict | None) -> Trajectory | None:
    if saved is None:
        return None
    return Trajectory(**{**saved, "tools": [ToolUse(**tool) for tool in saved["tools"]]})
