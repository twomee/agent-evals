"""A run's trajectory, read from its OpenTelemetry spans in CloudWatch (log group aws/spans).

Every span of a request carries the AgentCore session id (`session.id`), and every run has its
own session id, so a run's spans are the spans with its session id.

The reading is agent-agnostic. Both agents follow the GenAI semantic conventions:
    tools   spans with gen_ai.operation.name = execute_tool: gen_ai.tool.name, failed if ERROR
    turns   the agent's own `chat` spans. Not botocore's: every model call has one of each, so
            counting both would double the turns (seen in step 4). Not failed ones either: a
            throttled call that Strands made again is no turn (seen 2026-12-25)
    tokens  the invoke_agent spans' gen_ai.usage.*, each counted once. A question has a second
            one when its first answer named an unchecked status (common/fresh_status.py)

Not here: tool arguments. They are HMAC'd (hand-built) or redacted (Strands), on purpose, so a
wrong order id is caught by the answer instead (see evals/tasks.json, "similar-id").
"""

import json
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

SPANS_LOG_GROUP = "aws/spans"
AUTO_INSTRUMENTATION = "opentelemetry.instrumentation."  # scope prefix of library spans


@dataclass(frozen=True)
class ToolUse:
    name: str
    failed: bool


@dataclass(frozen=True)
class Trajectory:
    tools: list[ToolUse] = field(default_factory=list)
    turns: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    attempts: int = 1  # invoke_agent spans of the question


class SpansNotFoundError(RuntimeError):
    """Some runs' spans never arrived. Grading them without a trajectory would pass by default.

    found holds the runs that did arrive, so one lost trace doesn't throw away a paid eval."""

    def __init__(self, message: str, found: dict[str, Any]):
        super().__init__(message)
        self.found = found


def trajectory(spans: list[dict]) -> Trajectory | None:
    """None when the run has no invoke_agent span: the agent never ran (e.g. a 503 before the
    loop), or its spans haven't arrived yet."""
    attempts = [s["attributes"] for s in spans if _operation(s) == "invoke_agent"]
    if not attempts:
        return None
    tools = [
        ToolUse(
            name=s["attributes"].get("gen_ai.tool.name", "?"),
            # Ours sets ERROR; Strands also writes gen_ai.tool.status ("success" / "error").
            failed=s.get("status", {}).get("code") == "ERROR"
            or s["attributes"].get("gen_ai.tool.status") == "error",
        )
        for s in sorted(spans, key=lambda s: s.get("startTimeUnixNano", 0))
        if _operation(s) == "execute_tool"
    ]
    turns = sum(
        1
        for s in spans
        if _operation(s) == "chat"
        and not s["scope"]["name"].startswith(AUTO_INSTRUMENTATION)
        and s.get("status", {}).get("code") != "ERROR"
    )
    return Trajectory(
        tools=tools,
        turns=turns,
        input_tokens=sum(int(a.get("gen_ai.usage.input_tokens", 0)) for a in attempts),
        output_tokens=sum(int(a.get("gen_ai.usage.output_tokens", 0)) for a in attempts),
        attempts=len(attempts),
    )


def turn_trajectories(spans: list[dict]) -> list[Trajectory]:
    """A session's requests, oldest first. Each question is its own request, so its own trace."""
    traces: dict[str, list[dict]] = {}
    for span in spans:
        traces.setdefault(span["traceId"], []).append(span)
    started = {
        trace_id: span.get("startTimeUnixNano", 0)
        for trace_id, trace in traces.items()
        for span in trace
        if _operation(span) == "invoke_agent"
    }
    return [trajectory(traces[trace_id]) for trace_id in sorted(started, key=started.get)]


def _operation(span: dict) -> str | None:
    return span.get("attributes", {}).get("gen_ai.operation.name")


def group_by_session(messages: Iterable[str]) -> dict[str, list[dict]]:
    grouped: dict[str, list[dict]] = {}
    for message in messages:
        span = json.loads(message)
        session_id = span.get("attributes", {}).get("session.id")
        if session_id:
            grouped.setdefault(session_id, []).append(span)
    return grouped


class CloudWatchSpans:
    """Spans from the aws/spans log group (CloudWatch Transaction Search)."""

    def __init__(self, logs_client: Any, log_group: str = SPANS_LOG_GROUP):
        self._logs = logs_client
        self._log_group = log_group

    def since(self, start_ms: int) -> dict[str, list[dict]]:
        """Every span since start_ms, by session id. One scan, not one call per run: FilterLogEvents
        is rate limited, and one eval writes ~2,000 spans."""
        paginator = self._logs.get_paginator("filter_log_events")
        pages = paginator.paginate(logGroupName=self._log_group, startTime=start_ms)
        return group_by_session(event["message"] for page in pages for event in page["events"])


def wait_for_trajectories(
    source: CloudWatchSpans, session_ids: list[str], start_ms: int, **waiting: Any
) -> dict[str, Trajectory]:
    """One question per session: wait until every run has its invoke_agent span."""
    return _wait(
        source, session_ids, start_ms, lambda _, session_spans: trajectory(session_spans), **waiting
    )


def wait_for_turns(
    source: CloudWatchSpans, turns: dict[str, int], start_ms: int, **waiting: Any
) -> dict[str, list[Trajectory]]:
    """Several questions per session: wait until every answered turn has its trace. A session
    with only some of them is still missing: turn 2 must never be graded on turn 1's calls."""

    def read(session_id: str, session_spans: list[dict]) -> list[Trajectory] | None:
        found = turn_trajectories(session_spans)
        return found if len(found) >= turns[session_id] else None

    return _wait(source, list(turns), start_ms, read, **waiting)


def _wait[T](
    source: CloudWatchSpans,
    session_ids: list[str],
    start_ms: int,
    read: Callable[[str, list[dict]], T | None],
    *,
    timeout_seconds: float = 600,
    poll_seconds: float = 30,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, T]:
    """Spans arrive 1-2 minutes after the request. Wait for every session, or fail loudly with
    how many are missing."""
    deadline = clock() + timeout_seconds
    while True:
        spans = source.since(start_ms)
        found = {sid: t for sid in session_ids if (t := read(sid, spans.get(sid, [])))}
        missing = [sid for sid in session_ids if sid not in found]
        if not missing:
            return found
        if clock() >= deadline:
            raise SpansNotFoundError(
                f"{len(missing)} of {len(session_ids)} runs have no invoke_agent span after "
                f"{timeout_seconds:.0f} s",
                found,
            )
        sleep(poll_seconds)
