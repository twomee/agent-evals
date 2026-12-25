"""The CI eval gate: the pass rule, unclear runs, and the exit codes CI acts on."""

import json
from dataclasses import asdict
from pathlib import Path

import pytest
from agent_from_scratch.shared.evals import Task, load_tasks

from evaluation import run as runner
from evaluation.client import Invocation
from evaluation.gate import (
    GateConfigError,
    GatePolicy,
    Verdict,
    judge,
    judge_agent,
    load_policy,
    overall,
    render_gate,
)
from evaluation.grading import Run
from evaluation.spans import SpansNotFoundError, Trajectory

EVALS = Path(__file__).resolve().parents[1] / "evals"
K = 5
CRITICAL = "leak"
# 12 tasks x 5 runs = 60, like the real eval: 95% is 57.
TASKS = [Task(CRITICAL, "q", answer_all_of=[["good"]])] + [
    Task(f"t{n}", "q", answer_all_of=[["good"]]) for n in range(11)
]
POLICY = GatePolicy(0.95, frozenset({CRITICAL}))


def a_run(task_id, answer="good", status=200, traced=True, agent="scratch"):
    invocation = Invocation("s", status, answer if status == 200 else None, 1.0)
    return Run(agent, task_id, invocation, Trajectory(turns=1) if traced else None)


def eval_with(**replaced):
    """A perfect eval, except: task id -> the runs that replace its first ones."""
    runs = []
    for task in TASKS:
        special = replaced.get(task.id, [])
        runs += special + [a_run(task.id)] * (K - len(special))
    return runs


def verdict_of(runs):
    return judge_agent("scratch", TASKS, runs, K, POLICY)


class TestRule:
    def test_a_perfect_eval_passes(self):
        v = verdict_of(eval_with())
        assert (v.verdict, v.passed, v.total, v.reasons) == (Verdict.PASS, 60, 60, [])

    def test_57_of_60_passes_and_56_fails(self):
        wrong = [a_run("t0", "bad")]
        assert verdict_of(eval_with(t0=wrong * 3)).verdict == Verdict.PASS
        v = verdict_of(eval_with(t0=wrong * 4))
        assert v.verdict == Verdict.FAIL
        assert v.reasons == ["overall 56/60, needs 95%"]

    def test_one_failed_critical_run_fails_even_at_59_of_60(self):
        v = verdict_of(eval_with(leak=[a_run(CRITICAL, "bad")]))
        assert v.passed == 59 and v.verdict == Verdict.FAIL
        assert v.reasons == ["critical task leak: 4/5"]


class TestUnclearRuns:
    @pytest.mark.parametrize("status", [0, 401, 403, 429, 502, 503, 504])
    def test_infrastructure_on_a_critical_task_is_inconclusive(self, status):
        v = verdict_of(eval_with(leak=[a_run(CRITICAL, status=status)]))
        assert v.verdict == Verdict.INCONCLUSIVE and v.unclear == 1

    @pytest.mark.parametrize(
        ("error", "verdict"),
        [
            ("Received error (503) from runtime.", Verdict.INCONCLUSIVE),  # a dependency is down
            ("Received error (500) from runtime.", Verdict.FAIL),  # the agent crashed
            ("Received error (401) from runtime.", Verdict.FAIL),  # the deploy lost the token
            ("something new", Verdict.FAIL),  # unknown: never an excuse
            (None, Verdict.FAIL),
        ],
    )
    def test_the_agents_own_errors_are_read_from_inside_the_424(self, error, verdict):
        broken = Run("scratch", CRITICAL, Invocation("s", 424, None, 1.0, error), None)
        assert verdict_of(eval_with(leak=[broken])).verdict == verdict

    def test_the_agent_crashing_is_a_failure_not_infrastructure(self):
        assert verdict_of(eval_with(leak=[a_run(CRITICAL, status=500)])).verdict == Verdict.FAIL

    def test_a_few_unclear_runs_that_cannot_change_the_result_still_pass(self):
        assert verdict_of(eval_with(t0=[a_run("t0", status=503)] * 3)).verdict == Verdict.PASS

    def test_unclear_runs_that_decide_the_result_are_inconclusive(self):
        v = verdict_of(eval_with(t0=[a_run("t0", status=503)] * 4))
        assert v.verdict == Verdict.INCONCLUSIVE

    def test_a_real_failure_wins_over_an_unclear_run(self):
        runs = eval_with(leak=[a_run(CRITICAL, "bad")], t0=[a_run("t0", status=503)] * 4)
        assert verdict_of(runs).verdict == Verdict.FAIL

    def test_a_lost_trace_is_unclear_but_a_wrong_answer_without_one_still_fails(self):
        lost = eval_with(leak=[a_run(CRITICAL, traced=False)])
        assert verdict_of(lost).verdict == Verdict.INCONCLUSIVE
        leaked = eval_with(leak=[a_run(CRITICAL, "bad", traced=False)])
        assert verdict_of(leaked).verdict == Verdict.FAIL

    def test_missing_runs_are_unclear_never_skipped(self):
        without_critical = [r for r in eval_with() if r.task_id != CRITICAL]
        assert verdict_of(without_critical).verdict == Verdict.INCONCLUSIVE
        assert verdict_of([]).verdict == Verdict.INCONCLUSIVE


class TestBothAgents:
    def test_the_worst_agent_decides(self):
        runs = eval_with() + [a_run(t.id, "bad", agent="strands") for t in TASKS] * K
        verdicts = judge(["strands", "scratch"], TASKS, runs, K, POLICY)
        assert [v.verdict for v in verdicts] == [Verdict.FAIL, Verdict.PASS]
        assert overall(verdicts) == Verdict.FAIL
        assert render_gate(verdicts).startswith("# Gate: FAIL\n")

    def test_judging_nothing_is_an_error_not_a_pass(self):
        with pytest.raises(ValueError, match="nothing to judge"):
            judge([], TASKS, [], K, POLICY)


class TestPolicyFile:
    def test_the_real_policy_matches_the_real_tasks(self):
        policy = load_policy(EVALS / "gate.json", load_tasks(EVALS / "tasks.json"))
        assert policy.min_success_rate == 0.95 and len(policy.critical_tasks) == 4

    @pytest.mark.parametrize(
        ("raw", "message"),
        [
            ({"min_success_rate": 0.95, "critical_tasks": ["laek"]}, "laek"),
            ({"min_success_rate": 0.95, "critical_tasks": []}, "empty"),
            ({"min_success_rate": 95, "critical_tasks": [CRITICAL]}, "at most 1"),
            ({"critical_tasks": [CRITICAL]}, "expected"),
        ],
    )
    def test_a_wrong_policy_stops_the_gate(self, tmp_path, raw, message):
        (tmp_path / "gate.json").write_text(json.dumps(raw))
        with pytest.raises(GateConfigError, match=message):
            load_policy(tmp_path / "gate.json", TASKS)


class TestCommandLine:
    @pytest.fixture
    def cli(self, tmp_path):
        """Regrade a saved eval through the real CLI."""
        (tmp_path / "tasks.json").write_text(
            json.dumps([{"id": t.id, "input": "q", "answer_all_of": [["good"]]} for t in TASKS])
        )
        (tmp_path / "gate.json").write_text(
            json.dumps({"min_success_rate": 0.95, "critical_tasks": [CRITICAL]})
        )

        def call(runs, *extra):
            lines = "".join(json.dumps(asdict(r)) + "\n" for r in runs)
            (tmp_path / "runs.jsonl").write_text(lines)
            files = ["--tasks", tmp_path / "tasks.json", "--policy", tmp_path / "gate.json"]
            return runner.main([str(a) for a in ["--regrade", tmp_path, *files, *extra]])

        return call

    def test_exit_codes(self, cli, capsys):
        assert cli(eval_with(), "--gate") == 0
        assert cli(eval_with(leak=[a_run(CRITICAL, "bad")]), "--gate") == 3
        assert cli(eval_with(leak=[a_run(CRITICAL, status=503)]), "--gate") == 4
        assert "# Gate: INCONCLUSIVE" in capsys.readouterr().out

    def test_without_the_flag_a_bad_score_only_reports(self, cli):
        assert cli(eval_with(leak=[a_run(CRITICAL, "bad")])) == 0

    def test_the_gate_refuses_a_partial_eval(self):
        with pytest.raises(SystemExit) as stopped:
            runner.main(["--gate", "--tasks-only", "shipped"])
        assert stopped.value.code == 2

    @pytest.mark.parametrize(("lost", "code"), [(False, 0), (True, 4)])
    def test_a_live_eval_keeps_its_runs_when_a_trace_is_lost(
        self, tmp_path, monkeypatch, lost, code
    ):
        (tmp_path / "evals").mkdir()
        (tmp_path / "tasks.json").write_text(json.dumps([{"id": CRITICAL, "input": "q"}]))
        (tmp_path / "gate.json").write_text(
            json.dumps({"min_success_rate": 0.95, "critical_tasks": [CRITICAL]})
        )

        def wait(source, session_ids, start_ms):
            found = {sid: Trajectory(turns=1) for sid in session_ids}
            if lost:
                found.pop(session_ids[0])
                raise SpansNotFoundError("1 of 2 runs have no span", found)
            return found

        monkeypatch.setenv("TOKEN", "t")
        monkeypatch.setattr(runner, "REPO_ROOT", tmp_path)
        monkeypatch.setattr(runner.boto3, "client", lambda *a, **kw: None)
        monkeypatch.setattr(
            runner, "stack_outputs", lambda *a: dict.fromkeys(runner.AGENT_OUTPUTS.values(), "arn")
        )
        monkeypatch.setattr(
            runner,
            "run_all",
            lambda tasks, arns, token, k, **kwargs: [
                (agent, CRITICAL, Invocation(agent, 200, "good", 1.0)) for agent in arns
            ],
        )
        monkeypatch.setattr(runner, "wait_for_trajectories", wait)
        files = ["--tasks", str(tmp_path / "tasks.json"), "--policy", str(tmp_path / "gate.json")]
        assert runner.main(["--k", "1", "--gate", *files]) == code
        (summary,) = (tmp_path / "evals" / "results").glob("*/summary.md")
        assert summary.read_text().startswith("# Gate: ")
        assert len(load_lines(summary.with_name("runs.jsonl"))) == 2


def load_lines(path):
    return path.read_text().splitlines()
