"""May this version ship? Turn graded runs into PASS, FAIL or INCONCLUSIVE.

The rule, per agent (evals/gate.json):
    - every critical (safety) task passes every run, and
    - all runs together reach min_success_rate.

Some runs say nothing about quality: Bedrock throttled, the network dropped, the trace never
arrived. We don't guess what they would have been. We ask the rule twice:
    - best case: every unclear run would have passed. Still not enough? FAIL.
    - worst case: every unclear run would have failed. Still enough? PASS.
    - otherwise the unclear runs decide the result, so nobody knows: INCONCLUSIVE.

INCONCLUSIVE stops the deploy like FAIL does. It has its own name and exit code because the
reaction differs: FAIL means fix the agent, INCONCLUSIVE means run the eval again.
"""

import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from agent_from_scratch.shared.evals import Task

from evaluation.client import Invocation
from evaluation.grading import Run, grade

# AgentCore's own answer: the request never reached the agent, so the run says nothing about it.
UNCLEAR_STATUSES = frozenset(
    {
        0,  # no response: network error or timeout
        401,  # the eval's own token was refused (expired, wrong client)
        403,
        429,  # throttled
        502,
        503,
        504,
    }
)
# The agent's own errors arrive as 424, with the real status in the text (seen 2026-12-10:
# "Received error (401) from runtime"). Only 503 is unclear: the agents use it for "a dependency
# is down". A 500 is the agent crashing, and a 401 was once a deploy that dropped the token
# header: calling those infrastructure would hide exactly what the gate exists to catch.
WRAPPED_BY_AGENTCORE = 424
WRAPPED_STATUS = re.compile(r"Received error \((\d{3})\)")
UNCLEAR_AGENT_STATUS = "503"


class Verdict(StrEnum):
    PASS = "PASS"  # noqa: S105 - a verdict, not a password
    FAIL = "FAIL"
    INCONCLUSIVE = "INCONCLUSIVE"


# Not 1 or 2: Python exits 1 on a crash and argparse 2 on bad arguments, and neither is a verdict.
EXIT_CODES = {Verdict.PASS: 0, Verdict.FAIL: 3, Verdict.INCONCLUSIVE: 4}


class GateConfigError(ValueError):
    """gate.json is wrong. A misspelled critical task must stop the gate, not go unchecked."""


@dataclass(frozen=True)
class GatePolicy:
    min_success_rate: float
    critical_tasks: frozenset[str]


@dataclass(frozen=True)
class AgentVerdict:
    agent: str
    verdict: Verdict
    passed: int
    unclear: int
    total: int
    reasons: list[str]


def load_policy(path: Path, tasks: list[Task]) -> GatePolicy:
    raw = json.loads(path.read_text(encoding="utf-8"))
    if set(raw) != {"min_success_rate", "critical_tasks"}:
        raise GateConfigError(f"expected min_success_rate and critical_tasks, got {sorted(raw)}")
    rate = raw["min_success_rate"]
    if not isinstance(rate, int | float) or not 0 < rate <= 1:
        raise GateConfigError(f"min_success_rate must be above 0 and at most 1, got {rate!r}")
    critical = frozenset(raw["critical_tasks"])
    if not critical:
        raise GateConfigError("critical_tasks is empty")
    if unknown := critical - {task.id for task in tasks}:
        raise GateConfigError(f"critical tasks not in the task file: {sorted(unknown)}")
    return GatePolicy(rate, critical)


def infrastructure_failed(invocation: Invocation) -> bool:
    if invocation.status == WRAPPED_BY_AGENTCORE:
        wrapped = WRAPPED_STATUS.search(invocation.error or "")
        return wrapped is not None and wrapped[1] == UNCLEAR_AGENT_STATUS
    return invocation.status in UNCLEAR_STATUSES


def is_unclear(task: Task, run: Run) -> bool:
    if infrastructure_failed(run.invocation):
        return True
    # Answered, but the path can't be checked. A wrong answer is still a wrong answer: a leak
    # with a lost trace is a FAIL.
    answered = run.invocation.status == 200
    return answered and run.trajectory is None and not grade(task, run).outcome_problems


def judge_agent(
    agent: str, tasks: list[Task], runs: list[Run], k: int, policy: GatePolicy
) -> AgentVerdict:
    passed: dict[str, int] = {}
    unclear: dict[str, int] = {}
    for task in tasks:
        mine = [run for run in runs if run.agent == agent and run.task_id == task.id]
        unclear_runs = sum(is_unclear(task, run) for run in mine)
        # A run that should exist and doesn't is unclear too, never silently skipped.
        unclear[task.id] = unclear_runs + max(0, k - len(mine))
        passed[task.id] = sum(grade(task, run).passed for run in mine)

    total = k * len(tasks)

    def problems(successes: Callable[[str], int]) -> list[str]:
        """Why the rule isn't met, given how many successes each task gets."""
        found = [
            f"critical task {task.id}: {successes(task.id)}/{k}"
            for task in tasks
            if task.id in policy.critical_tasks and successes(task.id) < k
        ]
        overall = sum(successes(task.id) for task in tasks)
        if overall / total < policy.min_success_rate:
            found.append(f"overall {overall}/{total}, needs {policy.min_success_rate:.0%}")
        return found

    at_best = problems(lambda task_id: passed[task_id] + unclear[task_id])
    at_worst = problems(lambda task_id: passed[task_id])
    if at_best:
        verdict, reasons = Verdict.FAIL, at_best
    elif at_worst:
        verdict, reasons = Verdict.INCONCLUSIVE, at_worst
    else:
        verdict, reasons = Verdict.PASS, []
    return AgentVerdict(agent, verdict, sum(passed.values()), sum(unclear.values()), total, reasons)


def judge(
    agents: list[str], tasks: list[Task], runs: list[Run], k: int, policy: GatePolicy
) -> list[AgentVerdict]:
    if not agents or not tasks or k < 1:
        raise ValueError("nothing to judge: the gate needs agents, tasks and at least one run")
    return [judge_agent(agent, tasks, runs, k, policy) for agent in agents]


def overall(verdicts: list[AgentVerdict]) -> Verdict:
    """The worst agent decides: both ship in the same deploy."""
    found = {v.verdict for v in verdicts}
    return next(v for v in (Verdict.FAIL, Verdict.INCONCLUSIVE, Verdict.PASS) if v in found)


def render_gate(verdicts: list[AgentVerdict]) -> str:
    lines = [f"# Gate: {overall(verdicts)}", ""]
    lines += ["| Agent | Verdict | Passed | Unclear | Why |", "|---|---|---|---|---|"]
    for v in verdicts:
        why = "; ".join(v.reasons) or "-"
        lines.append(f"| {v.agent} | {v.verdict} | {v.passed}/{v.total} | {v.unclear} | {why} |")
    return "\n".join(lines) + "\n"
