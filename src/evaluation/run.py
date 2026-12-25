"""Evaluate both deployed agents: every task k times each, graded from the answer and the traces.

Run from src/, with a test user's access token in $TOKEN (README, "Get a token"):
    uv run python -m evaluation.run --k 5
    uv run python -m evaluation.run --k 1 --agents scratch --tasks-only shipped   # a quick check
    uv run python -m evaluation.run --regrade ../evals/results/<time>   # new graders, same runs
    uv run python -m evaluation.run --k 5 --gate   # and decide: exit 0 PASS, 3 FAIL, 4 INCONCLUSIVE
    uv run python -m evaluation.run --suite capability --k 5   # the harder tasks, no gate
In CI (.github/workflows/deploy-eval.yml) --ci-user signs in as the CI test customer instead.

It reads the Runtime ARNs from the stack's outputs (never hardcoded: a replaced Runtime has a
new ARN), calls each agent as the customer would, waits for the runs' spans to reach CloudWatch
(1-2 minutes), grades, and writes evals/results/<time>/ (runs.jsonl + summary.md).

The order is run-major and alternates agents (run 1: task A strands, task A scratch, task B...),
so a slow minute of Bedrock or the Gateway hits both agents, not one. --workers questions are
asked at the same time; use --workers 1 when the seconds per answer are what you measure.

This runner is a WORKFLOW: our code decides every step. For measuring, that's the right design.
"""

import argparse
import json
import os
import sys
import time
from collections import Counter
from dataclasses import asdict
from datetime import UTC, datetime
from functools import partial
from pathlib import Path

import boto3
from agent_from_scratch.shared.evals import Task, load_tasks

from evaluation import capability
from evaluation.ci_login import sign_in
from evaluation.client import Invocation, invoke, new_session_id
from evaluation.conversations import load_conversations
from evaluation.gate import EXIT_CODES, judge, load_policy, overall, render_gate
from evaluation.grading import AgentReport, Run, report
from evaluation.parallel import DEFAULT_WORKERS, run_in_parallel
from evaluation.spans import (
    CloudWatchSpans,
    SpansNotFoundError,
    ToolUse,
    Trajectory,
    wait_for_trajectories,
    wait_for_turns,
)

REGION = "eu-central-1"
STACK = "agent-evals-dev"
TASK_FILES = {"gate": "tasks.json", "capability": "capability.json"}
AGENT_OUTPUTS = {"strands": "AgentRuntimeArn", "scratch": "ScratchRuntimeArn"}
REPO_ROOT = Path(__file__).resolve().parents[2]


def stack_outputs(cloudformation, stack: str) -> dict[str, str]:
    outputs = cloudformation.describe_stacks(StackName=stack)["Stacks"][0]["Outputs"]
    return {o["OutputKey"]: o["OutputValue"] for o in outputs}


def run_all(
    tasks: list[Task],
    arns: dict[str, str],
    token: str,
    k: int,
    *,
    workers: int = DEFAULT_WORKERS,
    call=invoke,
    log=print,
) -> list[tuple[str, str, Invocation]]:
    def ask(agent: str, arn: str, task: Task) -> tuple[str, str, Invocation]:
        return agent, task.id, call(arn, token, task.input, new_session_id())

    jobs = [
        partial(ask, agent, arn, task)
        for _ in range(k)
        for task in tasks
        for agent, arn in arns.items()
    ]

    def show(done: int, result: tuple[str, str, Invocation]) -> None:
        agent, task_id, invocation = result
        log(
            f"[{done}/{len(jobs)}] {agent:8} {task_id:22} "
            f"{invocation.status} {invocation.seconds:5.1f}s"
        )

    return run_in_parallel(jobs, workers, show)


def render(reports: list[AgentReport], k: int, price_in: float | None, price_out: float | None):
    lines = [f"# Eval: {k} runs per task per agent", ""]
    lines += ["| | " + " | ".join(r.agent for r in reports) + " |"]
    lines += ["|---|" + "---|" * len(reports)]

    def row(label, values):
        lines.append(f"| {label} | " + " | ".join(values) + " |")

    row("Runs passed", [f"{sum(g.passed for g in r.grades)}/{r.runs}" for r in reports])
    row("Success rate", [f"{r.success_rate:.0%}" for r in reports])
    row(
        f"Reliable tasks (pass^{k} = 1)",
        [f"{r.reliable_tasks}/{len(r.summaries)}" for r in reports],
    )
    row("Avg tokens per run", [f"{_avg(r, 'tokens'):,.0f}" for r in reports])
    row("Avg seconds per run", [f"{_avg(r, 'seconds'):.1f}" for r in reports])
    if price_in is not None and price_out is not None:
        row(
            "Cost, all runs (USD)",
            [
                f"{(r.total_input_tokens * price_in + r.total_output_tokens * price_out) / 1e6:.4f}"
                for r in reports
            ],
        )
    lines += ["", "## Per task (passes / runs)", ""]
    lines += ["| Task | " + " | ".join(r.agent for r in reports) + " |"]
    lines += ["|---|" + "---|" * len(reports)]
    for index, summary in enumerate(reports[0].summaries):
        cells = [f"{r.summaries[index].passes}/{r.summaries[index].runs}" for r in reports]
        lines.append(f"| {summary.task_id} | " + " | ".join(cells) + " |")
    lines += ["", "## Failed runs", ""]
    for r in reports:
        for g in r.grades:
            if not g.passed:
                problems = "; ".join(g.outcome_problems + g.trajectory_problems)
                lines.append(f"- {r.agent} `{g.task_id}` session `{g.trace}`: {problems}")
    return "\n".join(lines).rstrip() + "\n"  # one newline at the end (pre-commit checks it)


def _avg(r: AgentReport, what: str) -> float:
    values = [g.input_tokens + g.output_tokens if what == "tokens" else g.seconds for g in r.grades]
    return sum(values) / len(values) if values else 0.0


def load_runs(path: Path) -> list[Run]:
    """Runs saved by an earlier eval. Regrading them changes only the grader, not the answers:
    the fair way to check a grader fix (and free: no agent is called)."""
    runs = []
    for line in path.read_text(encoding="utf-8").splitlines():
        raw = json.loads(line)
        saved = raw["trajectory"]
        trajectory = None
        if saved is not None:
            tools = [ToolUse(**tool) for tool in saved["tools"]]
            trajectory = Trajectory(**{**saved, "tools": tools})
        runs.append(Run(raw["agent"], raw["task_id"], Invocation(**raw["invocation"]), trajectory))
    return runs


def agents_in(runs: list[Run]) -> list[str]:
    return list(dict.fromkeys(run.agent for run in runs))


def runs_per_task(runs: list[Run]) -> int:
    """k of a saved eval: the most runs any agent has of any task (a lost run doesn't lower it)."""
    return max(Counter((run.agent, run.task_id) for run in runs).values(), default=0)


def regrade(results_dir: Path, tasks: list[Task]) -> str:
    runs = load_runs(results_dir / "runs.jsonl")
    reports = [report(agent, tasks, runs) for agent in agents_in(runs)]
    summary = render(reports, runs_per_task(runs), None, None)
    (results_dir / "summary-regraded.md").write_text(summary, encoding="utf-8")
    return summary


def positive(text: str) -> int:
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return value


def can_sign_in(args: argparse.Namespace) -> bool:
    if args.ci_user or os.environ.get("TOKEN", "").strip():
        return True
    print("Set $TOKEN to a test user's access token first (README).", file=sys.stderr)
    return False


def selected(tasks: list, only: str) -> list:
    wanted = set(only.split(",")) if only else {t.id for t in tasks}
    return [t for t in tasks if t.id in wanted]


def connect(args: argparse.Namespace) -> tuple[dict[str, str], str]:
    """The agents' ARNs and the customer's token."""
    outputs = stack_outputs(boto3.client("cloudformation", region_name=REGION), STACK)
    arns = {name: outputs[AGENT_OUTPUTS[name]] for name in args.agents.split(",")}
    if not args.ci_user:
        return arns, os.environ["TOKEN"].strip()
    token = sign_in(
        boto3.client("secretsmanager", region_name=REGION),
        boto3.client("cognito-idp", region_name=REGION),
        STACK,
        outputs["UserPoolClientId"],
    )
    return arns, token


def results_folder(args: argparse.Namespace) -> Path:
    started = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    return args.out or REPO_ROOT / "evals" / "results" / started


def run_capability(args: argparse.Namespace, tasks_file: Path) -> int:
    conversations = selected(load_conversations(tasks_file), args.tasks_only)
    if args.regrade:
        summary = capability.render(conversations, capability.load(args.regrade))
        (args.regrade / "summary-regraded.md").write_text(summary, encoding="utf-8")
        print(summary)
        return 0
    if not can_sign_in(args):
        return 2
    arns, token = connect(args)

    start_ms = int(time.time() * 1000) - 60_000  # a minute of slack for clock skew
    asked = capability.ask_all(conversations, arns, token, args.k, workers=args.workers)
    turns = capability.answered_turns(asked)
    print(f"waiting for the spans of {len(turns)} conversations (1-2 minutes)...")
    spans = CloudWatchSpans(boto3.client("logs", region_name=REGION))
    try:
        trajectories = wait_for_turns(spans, turns, start_ms)
    except SpansNotFoundError as error:
        print(f"warning: {error}", file=sys.stderr)
        trajectories = error.found

    runs = capability.with_traces(asked, trajectories)
    summary = capability.render(conversations, runs)
    out = results_folder(args)
    capability.save(out, summary, runs)
    print(summary)
    print(f"written to {out}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--k", type=int, default=5)
    parser.add_argument(
        "--workers", type=positive, default=DEFAULT_WORKERS, help="questions at the same time"
    )
    parser.add_argument("--agents", default="strands,scratch")
    parser.add_argument("--suite", choices=list(TASK_FILES), default="gate")
    parser.add_argument("--tasks", type=Path, help="default: the suite's own file in evals/")
    parser.add_argument("--tasks-only", default="", help="comma-separated task ids")
    parser.add_argument("--price-in", type=float, help="USD per 1M input tokens")
    parser.add_argument("--price-out", type=float, help="USD per 1M output tokens")
    parser.add_argument("--regrade", type=Path, help="a results folder: grade its saved runs again")
    parser.add_argument("--gate", action="store_true", help="exit 0 PASS, 3 FAIL, 4 INCONCLUSIVE")
    parser.add_argument("--policy", type=Path, default=REPO_ROOT / "evals" / "gate.json")
    parser.add_argument("--ci-user", action="store_true", help="sign in as the CI test customer")
    parser.add_argument("--out", type=Path, help="results folder (default: evals/results/<time>)")
    args = parser.parse_args(argv)
    if args.gate and args.tasks_only:
        parser.error("--gate needs every task: --tasks-only could skip the critical ones")

    if args.gate and args.suite != "gate":
        parser.error("--gate judges the gate's own tasks: these ones are allowed to fail")

    # Read before any agent is called: a typo in a task file should not cost a whole eval.
    tasks_file = args.tasks or REPO_ROOT / "evals" / TASK_FILES[args.suite]
    if args.suite == "capability":
        return run_capability(args, tasks_file)
    all_tasks = load_tasks(tasks_file)
    policy = load_policy(args.policy, all_tasks) if args.gate else None

    if args.regrade:
        print(regrade(args.regrade, all_tasks))
        if policy is None:
            return 0
        saved = load_runs(args.regrade / "runs.jsonl")
        verdicts = judge(agents_in(saved), all_tasks, saved, runs_per_task(saved), policy)
        print(render_gate(verdicts))
        return EXIT_CODES[overall(verdicts)]

    if not can_sign_in(args):
        return 2
    tasks = selected(all_tasks, args.tasks_only)
    arns, token = connect(args)

    start_ms = int(time.time() * 1000) - 60_000  # a minute of slack for clock skew
    invocations = run_all(tasks, arns, token, args.k, workers=args.workers)

    # Only answered runs must have spans; a refused request (e.g. 503) may never reach the loop.
    answered = [i.session_id for _, _, i in invocations if i.status == 200]
    print(f"waiting for the spans of {len(answered)} runs (1-2 minutes)...")
    spans = CloudWatchSpans(boto3.client("logs", region_name=REGION))
    try:
        trajectories = wait_for_trajectories(spans, answered, start_ms)
    except SpansNotFoundError as error:
        # Keep the runs that arrived. The others are graded as failed, and unclear to the gate.
        print(f"warning: {error}", file=sys.stderr)
        trajectories = error.found

    runs = [Run(a, t, i, trajectories.get(i.session_id)) for a, t, i in invocations]
    reports = [report(agent, tasks, runs) for agent in arns]
    summary = render(reports, args.k, args.price_in, args.price_out)
    verdicts = judge(list(arns), tasks, runs, args.k, policy) if policy else []
    if verdicts:
        summary = render_gate(verdicts) + "\n" + summary

    out = results_folder(args)
    out.mkdir(parents=True)
    (out / "summary.md").write_text(summary, encoding="utf-8")
    with (out / "runs.jsonl").open("w", encoding="utf-8") as file:
        for run in runs:
            file.write(json.dumps(asdict(run), default=str) + "\n")
    print(summary)
    print(f"written to {out}")
    return EXIT_CODES[overall(verdicts)] if verdicts else 0


if __name__ == "__main__":
    sys.exit(main())
