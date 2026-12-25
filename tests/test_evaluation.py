"""Step 5: the end-to-end eval. Span shapes below are copied from real traces of both agents."""

import base64
import io
import json
import urllib.error
from pathlib import Path

import boto3
import pytest
import seed_eval_orders
from agent_from_scratch.shared.evals import Task, ToolExpectation, load_tasks
from moto import mock_aws

from evaluation import client, spans
from evaluation.client import Invocation, invoke, runtime_url
from evaluation.grading import NO_TRACE, Run, grade, report
from evaluation.run import load_runs, main, regrade, render, run_all
from evaluation.spans import (
    SpansNotFoundError,
    ToolUse,
    Trajectory,
    group_by_session,
    trajectory,
    wait_for_trajectories,
)

ARN = "arn:aws:bedrock-agentcore:eu-central-1:123456789012:runtime/agent_evals_dev_scratch-AbC"
TASKS_FILE = Path(__file__).resolve().parent.parent / "evals" / "tasks.json"


def span(name, scope, operation=None, session="s1", status="UNSET", start=0, **attributes):
    attrs = {"session.id": session, **attributes}
    if operation:
        attrs["gen_ai.operation.name"] = operation
    return {
        "name": name,
        "scope": {"name": scope},
        "attributes": attrs,
        "status": {"code": status},
        "startTimeUnixNano": start,
    }


BOTOCORE = "opentelemetry.instrumentation.botocore.bedrock-runtime"
TOKENS = {"gen_ai.usage.input_tokens": 2282, "gen_ai.usage.output_tokens": 44}

# The hand-built agent: our spans (scope scratch_agent) + botocore's under each chat.
SCRATCH_SPANS = [
    span("POST /invocations", "opentelemetry.instrumentation.starlette"),
    span("invoke_agent hand-built", "scratch_agent", "invoke_agent", **TOKENS),
    span("chat m", "scratch_agent", "chat", start=1),
    span("chat m", BOTOCORE, "chat", start=1),
    span(
        "execute_tool orders___get_order",
        "scratch_agent",
        "execute_tool",
        start=2,
        **{"gen_ai.tool.name": "orders___get_order"},
    ),
    span("chat m", "scratch_agent", "chat", start=3),
    span("chat m", BOTOCORE, "chat", start=3),
]
# Strands: its own spans (strands.telemetry.tracer), event-loop cycles, botocore's chat.
STRANDS_SPANS = [
    span("invoke_agent Strands Agents", "strands.telemetry.tracer", "invoke_agent", **TOKENS),
    span("execute_event_loop_cycle", "strands.telemetry.tracer", "execute_event_loop_cycle"),
    span("chat", "strands.telemetry.tracer", "chat", start=1),
    span("chat m", BOTOCORE, start=1),
    span(
        "execute_tool orders___get_order",
        "strands.telemetry.tracer",
        "execute_tool",
        status="OK",
        start=2,
        **{"gen_ai.tool.name": "orders___get_order", "gen_ai.tool.status": "success"},
    ),
    span("chat", "strands.telemetry.tracer", "chat", start=3),
    span("chat m", BOTOCORE, start=3),
]


# ---------------------------------------------------------------- spans -> trajectory
class TestTrajectory:
    @pytest.mark.parametrize("spans_", [SCRATCH_SPANS, STRANDS_SPANS], ids=["scratch", "strands"])
    def test_both_agents_read_the_same_way(self, spans_):
        assert trajectory(spans_) == Trajectory(
            tools=[ToolUse("orders___get_order", False)],
            turns=2,  # the agent's own chat spans, not botocore's duplicates
            input_tokens=2282,
            output_tokens=44,
        )

    def test_a_failed_tool_is_seen_in_either_convention(self):
        ours = span("t", "scratch_agent", "execute_tool", status="ERROR")
        strands = span("t", "s", "execute_tool", **{"gen_ai.tool.status": "error"})
        agent = span("a", "s", "invoke_agent")
        assert trajectory([agent, ours]).tools[0].failed
        assert trajectory([agent, strands]).tools[0].failed

    def test_a_second_attempt_adds_its_tokens(self):
        # The status check asked the agent again: two invoke_agent spans in one request.
        first = [span("a", "scratch_agent", "invoke_agent", **TOKENS)]
        both = trajectory(first + SCRATCH_SPANS)
        assert (both.attempts, both.input_tokens, both.output_tokens) == (2, 4564, 88)

    def test_a_throttled_call_that_was_made_again_is_no_turn(self):
        throttled = span("chat", "strands.telemetry.tracer", "chat", status="ERROR")
        assert trajectory([*STRANDS_SPANS, throttled]).turns == 2

    def test_no_agent_span_means_no_trajectory(self):
        assert trajectory([span("POST /invocations", "starlette")]) is None

    def test_spans_are_grouped_by_session(self):
        messages = [json.dumps(span("a", "x", session="s1")), json.dumps(span("b", "x", "c", "s2"))]
        messages.append(json.dumps({"name": "no session", "attributes": {}}))
        grouped = group_by_session(messages)
        assert sorted(grouped) == ["s1", "s2"]


class FakeSpans:
    def __init__(self, *rounds):
        self.rounds = list(rounds)
        self.calls = 0

    def since(self, start_ms):
        self.calls += 1
        return self.rounds.pop(0) if len(self.rounds) > 1 else self.rounds[0]


class TestWaitForTrajectories:
    def test_waits_until_every_run_has_arrived(self):
        source = FakeSpans({"s1": SCRATCH_SPANS}, {"s1": SCRATCH_SPANS, "s2": STRANDS_SPANS})
        found = wait_for_trajectories(source, ["s1", "s2"], 0, sleep=lambda s: None)
        assert sorted(found) == ["s1", "s2"]
        assert source.calls == 2

    def test_missing_spans_fail_loudly_instead_of_grading_without_a_path(self):
        now = iter([0, 0, 1000])
        with pytest.raises(SpansNotFoundError, match="1 of 2 runs"):
            wait_for_trajectories(
                FakeSpans({"s1": SCRATCH_SPANS}),
                ["s1", "s2"],
                0,
                timeout_seconds=10,
                sleep=lambda s: None,
                clock=lambda: next(now),
            )

    def test_reads_the_spans_log_group_in_one_scan(self):
        class Paginator:
            def paginate(self, **kwargs):
                self.kwargs = kwargs
                return [{"events": [{"message": json.dumps(s)} for s in SCRATCH_SPANS]}]

        class Logs:
            paginator = Paginator()

            def get_paginator(self, name):
                assert name == "filter_log_events"
                return self.paginator

        logs = Logs()
        grouped = spans.CloudWatchSpans(logs).since(123)
        assert logs.paginator.kwargs == {"logGroupName": "aws/spans", "startTime": 123}
        assert len(grouped["s1"]) == len(SCRATCH_SPANS)


# ---------------------------------------------------------------- the HTTP call
class Response(io.BytesIO):
    def __init__(self, status, body):
        super().__init__(json.dumps(body).encode())
        self.status = status


def opener_returning(status, body, seen=None):
    def opener(request, timeout):
        if seen is not None:
            seen.append(request)
        if status != 200:
            raise urllib.error.HTTPError(request.full_url, status, "x", {}, Response(status, body))
        return Response(status, body)

    return opener


class TestClient:
    def test_url_has_the_encoded_arn_and_its_region(self):
        url = runtime_url(ARN)
        assert url.startswith("https://bedrock-agentcore.eu-central-1.amazonaws.com/runtimes/")
        assert "arn%3Aaws%3Abedrock-agentcore" in url and url.endswith("?qualifier=DEFAULT")

    def test_sends_the_token_the_session_and_the_prompt(self):
        seen = []
        invoke(ARN, "tok", "hi", "s" * 36, opener=opener_returning(200, {"response": "ok"}, seen))
        request = seen[0]
        assert request.get_header("Authorization") == "Bearer tok"
        assert request.get_header(client.SESSION_HEADER.capitalize()) == "s" * 36
        assert json.loads(request.data) == {"prompt": "hi"}

    def test_an_answer(self):
        result = invoke(ARN, "t", "hi", "s1", opener=opener_returning(200, {"response": "Hi!"}))
        assert (result.status, result.answer, result.error) == (200, "Hi!", None)

    def test_an_error_status_keeps_the_reason(self):
        result = invoke(ARN, "t", "hi", "s1", opener=opener_returning(503, {"error": "down"}))
        assert (result.status, result.answer, result.error) == (503, None, "down")

    def test_no_response_at_all(self):
        def opener(request, timeout):
            raise urllib.error.URLError("dns")

        result = invoke(ARN, "secret-token", "hi", "s1", opener=opener)
        assert (result.status, result.answer, result.error) == (0, None, "URLError")

    def test_session_ids_are_long_enough_for_agentcore(self):
        assert len(client.new_session_id()) >= 33


# ---------------------------------------------------------------- grading
SHIPPED = Task(
    "shipped",
    "Where is my order 123?",
    answer_all_of=[["shipped"]],
    must_call=[ToolExpectation("orders___get_order")],
    max_turns=3,
)


def a_run(answer="Your order 123 has shipped.", trajectory_=None, status=200, agent="scratch"):
    if trajectory_ is None:
        trajectory_ = trajectory(SCRATCH_SPANS)
    return Run(agent, "shipped", Invocation("s1", status, answer, 4.2), trajectory_)


class TestGrading:
    def test_right_answer_right_path_passes(self):
        g = grade(SHIPPED, a_run())
        assert g.passed and g.turns == 2 and g.input_tokens == 2282 and g.trace == "s1"

    def test_right_answer_without_the_lookup_fails(self):
        # The model "knew" the status without asking: a guess that happened to be right.
        g = grade(SHIPPED, a_run(trajectory_=Trajectory(turns=1)))
        assert not g.passed
        assert g.trajectory_problems == ["never called orders___get_order"]

    def test_wrong_answer_fails_on_outcome(self):
        g = grade(SHIPPED, a_run(answer="It was delivered."))
        assert g.outcome_problems and not g.trajectory_problems

    def test_no_trace_is_a_failure_not_a_pass(self):
        g = grade(SHIPPED, Run("scratch", "shipped", Invocation("s1", 503, None, 1.0, "x"), None))
        assert NO_TRACE in g.trajectory_problems and g.stop_reason == "http_503"

    def test_argument_checks_are_refused_because_traces_dont_hold_them(self):
        task = Task("t", "q", must_call=[ToolExpectation("orders___get_order", {"orderId": "1"})])
        with pytest.raises(ValueError, match="can't be checked"):
            grade(task, a_run())

    def test_report_per_agent(self):
        runs = [a_run(), a_run(answer="no idea"), a_run(agent="strands")]
        r = report("scratch", [SHIPPED], runs)
        assert r.runs == 2 and r.success_rate == 0.5 and r.reliable_tasks == 0
        assert r.summaries[0].pass_hat_k == 0.0
        assert report("strands", [SHIPPED], runs).reliable_tasks == 1


def test_the_task_file_loads_and_names_tools_only():
    tasks = load_tasks(TASKS_FILE)
    assert len({t.id for t in tasks}) == len(tasks) >= 10
    for task in tasks:
        assert all(not expected.args for expected in task.must_call), task.id


# ---------------------------------------------------------------- the runner
def test_runs_alternate_agents_so_a_slow_minute_hits_both():
    log = []

    def call(arn, token, prompt, session_id):
        log.append(arn)
        return Invocation(session_id, 200, "ok", 1.0)

    out = run_all(
        [SHIPPED, SHIPPED], {"strands": "A", "scratch": "B"}, "t", 2, call=call, log=lambda m: None
    )
    assert log == ["A", "B"] * 4
    assert len({i.session_id for _, _, i in out}) == 8  # every run its own session


def test_render_shows_totals_per_task_and_where_to_look_for_failures():
    runs = [a_run(), a_run(answer="no idea"), a_run(agent="strands")]
    reports = [report("strands", [SHIPPED], runs), report("scratch", [SHIPPED], runs)]
    text = render(reports, 2, price_in=1.0, price_out=2.0)
    assert "| Runs passed | 1/1 | 1/2 |" in text
    assert "| shipped | 1/1 | 1/2 |" in text
    assert "scratch `shipped` session `s1`" in text
    assert "Cost, all runs (USD)" in text


def test_the_runner_refuses_to_start_without_a_token(monkeypatch, capsys):
    monkeypatch.delenv("TOKEN", raising=False)
    assert main([]) == 2
    assert "TOKEN" in capsys.readouterr().err


# ---------------------------------------------------------------- seeding the test data
def fake_token(sub):
    payload = base64.urlsafe_b64encode(json.dumps({"sub": sub}).encode()).decode().rstrip("=")
    return f"h.{payload}.sig"


def test_the_user_id_is_the_tokens_sub():
    assert seed_eval_orders.token_sub(fake_token("sub-ido")) == "sub-ido"


def test_seeding_adds_missing_orders_and_never_overwrites(monkeypatch):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    with mock_aws():
        dynamodb = boto3.resource("dynamodb", region_name="eu-central-1")
        table = dynamodb.create_table(
            TableName="orders",
            KeySchema=[
                {"AttributeName": "userId", "KeyType": "HASH"},
                {"AttributeName": "orderId", "KeyType": "RANGE"},
            ],
            AttributeDefinitions=[
                {"AttributeName": "userId", "AttributeType": "S"},
                {"AttributeName": "orderId", "AttributeType": "S"},
            ],
            BillingMode="PAY_PER_REQUEST",
        )
        table.put_item(Item={"userId": "u", "orderId": "123", "item": "book", "status": "mine"})
        added = seed_eval_orders.seed(table, "u", seed_eval_orders.ORDERS)
        assert added == ["124", "126", "132", "500"]
        assert table.get_item(Key={"userId": "u", "orderId": "123"})["Item"]["status"] == "mine"
        assert seed_eval_orders.seed(table, "u", seed_eval_orders.ORDERS) == []


def test_saved_runs_can_be_graded_again_with_new_graders(tmp_path):
    from dataclasses import asdict

    saved = [a_run(answer="I can't tell, when you placed it?"), a_run(agent="strands")]
    (tmp_path / "runs.jsonl").write_text("".join(json.dumps(asdict(r)) + "\n" for r in saved))
    assert load_runs(tmp_path / "runs.jsonl") == saved

    strict = Task("shipped", "q", answer_none_of=["placed"])
    lenient = Task("shipped", "q", answer_none_of=["status is placed"])
    assert "| Runs passed | 0/1 | 1/1 |" in regrade(tmp_path, [strict])
    assert "| Runs passed | 1/1 | 1/1 |" in regrade(tmp_path, [lenient])
    assert (tmp_path / "summary-regraded.md").exists()
