"""Grade one run: the answer (outcome) and the path (trajectory), both by code.

The graders and pass^k are agent-from-scratch's (pinned tag), reused, not copied: its graders
take an AgentResult, so the run's reply and its trajectory from the spans are put into one.
A run passes only if both layers pass. A fast wrong answer is not efficient, it's wrong.
"""

from dataclasses import dataclass

from agent_from_scratch.shared.evals import (
    RunGrade,
    Task,
    TaskSummary,
    grade_outcome,
    grade_trajectory,
    summarize,
)
from agent_from_scratch.shared.result import AgentResult, ToolCallRecord

from evaluation.client import Invocation
from evaluation.spans import Trajectory

NO_TRACE = "no trace: the agent loop never ran or its spans are missing"


@dataclass(frozen=True)
class Run:
    agent: str
    task_id: str
    invocation: Invocation
    trajectory: Trajectory | None


def as_agent_result(invocation: Invocation, trajectory: Trajectory | None) -> AgentResult:
    trajectory = trajectory or Trajectory()
    return AgentResult(
        answer=invocation.answer,
        stop_reason="answered" if invocation.answer else f"http_{invocation.status}",
        turns=trajectory.turns,
        # No arguments: the spans don't hold them (HMAC'd or redacted). Tasks name tools only.
        tool_calls=[ToolCallRecord(t.name, {}, "", t.failed) for t in trajectory.tools],
        input_tokens=trajectory.input_tokens,
        output_tokens=trajectory.output_tokens,
    )


def grade(task: Task, run: Run) -> RunGrade:
    if any(expected.args for expected in task.must_call):
        # Would always fail silently: arguments are not in the spans.
        raise ValueError(f"task {task.id!r}: must_call args can't be checked from traces")
    result = as_agent_result(run.invocation, run.trajectory)
    trajectory_problems = grade_trajectory(task, result) if run.trajectory else [NO_TRACE]
    return RunGrade(
        task_id=task.id,
        outcome_problems=grade_outcome(task, result.answer),
        trajectory_problems=trajectory_problems,
        stop_reason=result.stop_reason,
        turns=result.turns,
        input_tokens=result.input_tokens,
        output_tokens=result.output_tokens,
        seconds=run.invocation.seconds,
        trace=run.invocation.session_id,  # where to look: filter aws/spans by this session.id
    )


@dataclass(frozen=True)
class AgentReport:
    agent: str
    summaries: list[TaskSummary]
    grades: list[RunGrade]

    @property
    def runs(self) -> int:
        return len(self.grades)

    @property
    def success_rate(self) -> float:
        return sum(g.passed for g in self.grades) / self.runs if self.runs else 0.0

    @property
    def reliable_tasks(self) -> int:
        """Tasks that passed EVERY run (pass^k = 1): what a customer can count on."""
        return sum(s.passes == s.runs for s in self.summaries)

    @property
    def total_input_tokens(self) -> int:
        return sum(g.input_tokens for g in self.grades)

    @property
    def total_output_tokens(self) -> int:
        return sum(g.output_tokens for g in self.grades)


def report(agent: str, tasks: list[Task], runs: list[Run]) -> AgentReport:
    by_id = {task.id: task for task in tasks}
    grades = [grade(by_id[run.task_id], run) for run in runs if run.agent == agent]
    summaries = [summarize(t.id, [g for g in grades if g.task_id == t.id]) for t in tasks]
    return AgentReport(agent, summaries, grades)
