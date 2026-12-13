"""One call to a deployed agent, exactly as a signed-in customer makes it (README, "Call the
deployed agent"): HTTPS POST with the customer's Cognito access token and a session id.

Each run gets a NEW session id. That makes every run independent (the hand-built agent's memory
starts empty) and lets us find the run's spans afterwards: AgentCore puts the session id on
every span of the request.
"""

import json
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

ENDPOINT = "https://bedrock-agentcore.{region}.amazonaws.com/runtimes/{arn}/invocations"
SESSION_HEADER = "X-Amzn-Bedrock-AgentCore-Runtime-Session-Id"
TIMEOUT_SECONDS = 120  # longer than the agent's own model timeout (60 s)


@dataclass(frozen=True)
class Invocation:
    session_id: str
    status: int  # HTTP status; 0 when the call never got a response
    answer: str | None  # the "response" field of a 200, else None
    seconds: float  # as the customer feels it: request sent -> reply read
    error: str | None = None  # why there is no answer: the reply's "error", or the network


def runtime_url(arn: str) -> str:
    region = arn.split(":")[3]
    return ENDPOINT.format(region=region, arn=urllib.parse.quote(arn, safe="")) + (
        "?qualifier=DEFAULT"
    )


def new_session_id() -> str:
    return str(uuid.uuid4())  # 36 characters; AgentCore requires at least 33


def invoke(
    arn: str,
    token: str,
    prompt: str,
    session_id: str,
    *,
    opener: Callable[..., Any] = urllib.request.urlopen,
    clock: Callable[[], float] = time.perf_counter,
) -> Invocation:
    request = urllib.request.Request(  # noqa: S310 - the URL is built from our own Runtime ARN
        runtime_url(arn),
        data=json.dumps({"prompt": prompt}).encode("utf-8"),
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            SESSION_HEADER: session_id,
        },
    )
    started = clock()
    try:
        with opener(request, timeout=TIMEOUT_SECONDS) as response:
            status, raw = response.status, response.read()
    except urllib.error.HTTPError as error:
        status, raw = error.code, error.read()
    except (urllib.error.URLError, TimeoutError) as error:
        # Never the request: it carries the token.
        return Invocation(session_id, 0, None, clock() - started, type(error).__name__)
    seconds = clock() - started
    body = _json(raw)
    answer = body.get("response") if status == 200 else None
    return Invocation(session_id, status, answer, seconds, None if answer else _error(body))


def _json(raw: bytes) -> dict:
    try:
        value = json.loads(raw)
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def _error(body: dict) -> str:
    return str(body.get("error") or body.get("message") or "no answer in the reply")
