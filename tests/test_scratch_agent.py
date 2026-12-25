import importlib
import json
import runpy
import sys
from types import SimpleNamespace

import boto3
import pytest
from agent_from_scratch.manual.llm import LLMError
from agent_from_scratch.mcp_tools.client import McpConnectionError
from agent_from_scratch.shared.tools import Tool
from fakes import FakeStore, FakeVerifier
from moto import mock_aws

from common.config import MissingSettingError
from common.sessions import InvalidSessionError, Session, SessionStoreError
from common.support import SYSTEM_PROMPT, authorization_header, bearer_token
from scratch_agent.loops import load_loop
from scratch_agent.settings import ScratchSettings
from scratch_agent.support import (
    ToolsMisconfiguredError,
    ToolsUnavailableError,
    answer,
    check_tools,
)
from scratch_agent.telemetry import TelemetryConfigError

GATEWAY = "https://gw.example/mcp"
ENV = {
    "MODEL_REGION": "il-central-1",
    "MODEL_ID": "global.m",
    "GATEWAY_URL": GATEWAY,
    "SESSIONS_TABLE": "sessions",
    "AWS_REGION": "eu-central-1",
    "COGNITO_ISSUER": "https://cognito-idp.eu-central-1.amazonaws.com/pool",
    "APP_CLIENT_ID": "client",
    "TRACE_HMAC_SECRET": "trace-hmac-key",
    "AGENT_LOOP": "hand-built",
}
FAKE_AWS = {"AWS_ACCESS_KEY_ID": "testing", "AWS_SECRET_ACCESS_KEY": "testing"}
SCHEMA = {"type": "function", "function": {"name": "orders___get_order", "parameters": {}}}


def order_reply(orderId):  # noqa: N803 - the Gateway's argument name
    return json.dumps({"ok": True, "order": {"orderId": orderId, "status": "shipped"}})


def order_tool(fn=order_reply):
    return {"orders___get_order": Tool(fn, SCHEMA)}


class FakeToolbox:
    """Stands in for McpToolbox: a context manager with tools(). Records open and close."""

    def __init__(self, tools=None, list_error=None):
        self._tools = order_tool() if tools is None else tools
        self._list_error = list_error
        self.closed = False

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.closed = True

    def tools(self):
        if self._list_error:
            raise self._list_error
        return self._tools


def opener(*outcomes):
    """open_toolbox() that returns (or raises) each outcome in turn, and counts the calls."""
    queue = list(outcomes)

    def open_toolbox():
        open_toolbox.calls += 1
        item = queue.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    open_toolbox.calls = 0
    return open_toolbox


def scripted_llm(*replies):
    """An llm(messages, schemas) returning Ollama-shaped replies; records what it was sent."""
    queue = list(replies)

    def llm(messages, schemas):
        llm.requests.append(([dict(m) for m in messages], schemas))  # a copy: the loop appends
        item = queue.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    llm.requests = []
    return llm


def says(text):
    return {"message": {"role": "assistant", "content": text}, "prompt_eval_count": 50}


def calls_get_order(order_id):
    call = {
        "id": "t1",
        "function": {"name": "orders___get_order", "arguments": {"orderId": order_id}},
    }
    return {"message": {"role": "assistant", "content": "", "tool_calls": [call]}}


NO_WAIT = {"sleep": lambda seconds: None}


# ---------------------------------------------------------------- shared helpers
class TestCommonSupport:
    @pytest.mark.parametrize(
        ("value", "token"),
        [("Bearer abc", "abc"), ("bearer  abc ", "abc"), ("abc", "abc"), ("Bearer", "Bearer")],
    )
    def test_bearer_token_strips_the_scheme_only(self, value, token):
        assert bearer_token(value) == token

    def test_authorization_header_is_case_insensitive_and_rejects_blank(self):
        assert authorization_header({"AUTHORIZATION": "Bearer x"}) == "Bearer x"
        assert authorization_header({"Authorization": "  "}) is None
        assert authorization_header(None) is None


class TestSettings:
    def test_missing_setting_fails_loudly(self, monkeypatch):
        for name, value in ENV.items():
            monkeypatch.setenv(name, value)
        monkeypatch.delenv("GATEWAY_URL")
        with pytest.raises(MissingSettingError, match="GATEWAY_URL"):
            ScratchSettings.from_env()


# ---------------------------------------------------------------- required tools
class TestCheckTools:
    def test_gateway_prefixed_name_counts(self):
        check_tools(order_tool())  # no error

    def test_no_tools_is_a_setup_bug(self):
        with pytest.raises(ToolsMisconfiguredError):
            check_tools({})

    def test_missing_core_tool_is_unavailable(self):
        other = {"orders___cancel_order": Tool(lambda: "", SCHEMA)}
        with pytest.raises(ToolsUnavailableError, match="get_order"):
            check_tools(other)

    def test_a_name_that_only_ends_like_it_does_not_count(self):
        with pytest.raises(ToolsUnavailableError):
            check_tools({"not_get_order": Tool(lambda: "", SCHEMA)})


# ---------------------------------------------------------------- one request
class TestAnswer:
    def test_runs_the_loop_with_gateway_tools_and_the_shared_prompt(self):
        toolbox = FakeToolbox()
        llm = scripted_llm(calls_get_order("42"), says("Order 42 has shipped."))

        reply = answer({"prompt": "Where is order 42?"}, opener(toolbox), llm, **NO_WAIT)

        assert reply.status == 200
        assert reply.body["response"] == "Order 42 has shipped."
        assert reply.body["tools"] == ["orders___get_order"]
        assert reply.body["turns"] == 2
        first_messages, schemas = llm.requests[0]
        assert first_messages[0] == {"role": "system", "content": SYSTEM_PROMPT}
        assert schemas == [SCHEMA]
        # The Gateway connection is closed when the request ends.
        assert toolbox.closed

    def test_the_reply_carries_metadata_never_the_prompt(self):
        llm = scripted_llm(says("Which order?"))
        reply = answer({"prompt": "my secret address"}, opener(FakeToolbox()), llm, **NO_WAIT)
        assert set(reply.body) == {
            "response", "stop_reason", "turns", "tools", "input_tokens", "output_tokens",
            "history_turns", "session_saved", "attempts", "status_replaced",
        }  # fmt: skip
        assert "secret" not in str({k: v for k, v in reply.body.items() if k != "response"})

    def test_a_status_from_memory_is_looked_up_before_it_is_sent(self):
        store = FakeStore({("alice", "s1"): [("Where is order 42?", "It is processing.")]})
        llm = scripted_llm(
            says("It is processing."), calls_get_order("42"), says("It has been shipped.")
        )
        reply = answer(
            {"prompt": "What's its status?"}, opener(FakeToolbox()), llm,
            session=Session(store, "alice", "s1"), **NO_WAIT,
        )  # fmt: skip

        assert reply.body["response"] == "It has been shipped."
        assert (reply.body["attempts"], reply.body["turns"]) == (2, 3)
        assert reply.body["tools"] == ["orders___get_order"]
        # The second attempt starts from the same history: the first answer isn't in it.
        second = llm.requests[1][0]
        assert [m["content"] for m in second[1:3]] == ["Where is order 42?", "It is processing."]
        assert len(second) == 4 and second[3]["content"].startswith("What's its status?")
        # Saved as the customer asked it, without our added instruction.
        assert store.saves == [("alice", "s1", "What's its status?", "It has been shipped.")]

    def test_the_langgraph_loop_checks_inside_the_run_so_the_wrapper_has_nothing_to_do(self):
        store = FakeStore({("alice", "s1"): [("Where is order 42?", "It is processing.")]})
        llm = scripted_llm(
            says("It is processing."), calls_get_order("42"), says("It has been shipped.")
        )
        reply = answer(
            {"prompt": "What's its status?"}, opener(FakeToolbox()), llm,
            loop=load_loop("langgraph"), session=Session(store, "alice", "s1"), **NO_WAIT,
        )  # fmt: skip
        assert reply.body["response"] == "It has been shipped."
        assert (reply.body["attempts"], reply.body["turns"]) == (1, 3)
        assert store.saves == [("alice", "s1", "What's its status?", "It has been shipped.")]

    @pytest.mark.parametrize("found", [False, None], ids=["no such order", "tool failed"])
    def test_a_lookup_without_an_order_is_no_lookup(self, found):
        def down(orderId):  # noqa: N803 - the Gateway's argument name
            if found is None:
                raise RuntimeError("down")
            return json.dumps({"ok": False, "error": f"No order {orderId} found for this user"})

        llm = scripted_llm(*[calls_get_order("42"), says("It is processing.")] * 2)
        reply = answer(
            {"prompt": "Where is 42?"}, opener(FakeToolbox(order_tool(down))), llm, **NO_WAIT
        )
        assert reply.status == 200 and reply.body["status_replaced"] is True
        assert "processing" not in reply.body["response"]

    def test_bad_payload_never_opens_the_gateway_or_calls_the_model(self):
        llm = scripted_llm()
        open_toolbox = opener()
        reply = answer({"prompt": ""}, open_toolbox, llm, **NO_WAIT)
        assert reply.status == 400
        assert open_toolbox.calls == 0 and llm.requests == []

    def test_one_failed_connect_is_retried(self):
        open_toolbox = opener(McpConnectionError("blip"), FakeToolbox())
        reply = answer({"prompt": "hi"}, open_toolbox, scripted_llm(says("Hi")), **NO_WAIT)
        assert reply.status == 200
        assert open_toolbox.calls == 2

    def test_gateway_down_is_503_after_the_retry_and_no_model_call(self):
        llm = scripted_llm()
        open_toolbox = opener(McpConnectionError("down"), McpConnectionError("down"))
        reply = answer({"prompt": "hi"}, open_toolbox, llm, **NO_WAIT)
        assert reply.status == 503
        assert open_toolbox.calls == 2 and llm.requests == []
        # The caller sees a safe message, not the Gateway URL or the cause.
        assert "down" not in reply.body["error"]

    def test_tools_list_failure_is_503(self):
        toolbox = FakeToolbox(list_error=RuntimeError("boom"))
        reply = answer({"prompt": "hi"}, opener(toolbox), scripted_llm(), **NO_WAIT)
        assert reply.status == 503
        assert toolbox.closed

    def test_missing_get_order_is_503_before_any_model_call(self):
        llm = scripted_llm()
        toolbox = FakeToolbox(tools={"orders___other": Tool(lambda: "", SCHEMA)})
        reply = answer({"prompt": "hi"}, opener(toolbox), llm, **NO_WAIT)
        assert reply.status == 503
        assert llm.requests == []

    def test_empty_tool_list_is_500(self):
        reply = answer({"prompt": "hi"}, opener(FakeToolbox(tools={})), scripted_llm(), **NO_WAIT)
        assert reply.status == 500

    def test_model_down_is_503(self):
        llm = scripted_llm(LLMError("Bedrock ThrottlingException", retryable=True))
        reply = answer({"prompt": "hi"}, opener(FakeToolbox()), llm, **NO_WAIT)
        assert reply.status == 503
        assert reply.body["stop_reason"] == "llm_error"

    def test_a_loop_that_gives_up_is_500(self):
        # The same call every turn: the loop's guard stops it (loop_detected).
        llm = scripted_llm(*[calls_get_order("42")] * 10)
        reply = answer({"prompt": "hi"}, opener(FakeToolbox()), llm, **NO_WAIT)
        assert reply.status == 500
        assert reply.body["stop_reason"] != "answered"


# ---------------------------------------------------------------- the HTTP entry point
@pytest.fixture
def main(monkeypatch):
    for name, value in {**ENV, **FAKE_AWS}.items():
        monkeypatch.setenv(name, value)
    sys.modules.pop("scratch_agent.main", None)
    # Start-up reads the trace HMAC key from Secrets Manager: a fake one, in moto.
    with mock_aws():
        boto3.client("secretsmanager", region_name=ENV["AWS_REGION"]).create_secret(
            Name=ENV["TRACE_HMAC_SECRET"], SecretString="k" * 64
        )
        module = importlib.import_module("scratch_agent.main")
    monkeypatch.setattr(module, "_verifier", FakeVerifier())
    monkeypatch.setattr(module, "_sessions", FakeStore())
    return module


def context(headers, session_id=None):
    return SimpleNamespace(request_headers=headers, session_id=session_id)


class TestEntryPoint:
    def test_start_up_fails_without_the_trace_key(self, monkeypatch):
        # No secret in the account (or no permission to read it): the Runtime must not start.
        for name, value in {**ENV, **FAKE_AWS}.items():
            monkeypatch.setenv(name, value)
        sys.modules.pop("scratch_agent.main", None)
        with mock_aws(), pytest.raises(TelemetryConfigError, match="ResourceNotFoundException"):
            importlib.import_module("scratch_agent.main")

    def test_start_up_fails_without_settings(self, monkeypatch):
        for name in ENV:
            monkeypatch.delenv(name, raising=False)
        sys.modules.pop("scratch_agent.main", None)
        with pytest.raises(MissingSettingError):
            importlib.import_module("scratch_agent.main")

    def test_each_request_opens_the_gateway_with_its_own_customers_token(self, main, monkeypatch):
        opened = []

        def fake_toolbox(url, token):
            opened.append((url, token))
            return FakeToolbox()

        monkeypatch.setattr(main, "McpToolbox", fake_toolbox)
        monkeypatch.setattr(main, "_llm", lambda messages, schemas: says("Hi!"))

        first = main.invoke({"prompt": "hello"}, context({"Authorization": "Bearer A"}))
        main.invoke({"prompt": "hello"}, context({"authorization": "Bearer B"}))

        assert first.status_code == 200
        # The bare token: McpToolbox adds "Bearer " itself.
        assert opened == [(GATEWAY, "A"), (GATEWAY, "B")]

    @pytest.mark.parametrize("ctx", [None, context(None), context({"Authorization": " "})])
    def test_no_token_is_401_before_the_gateway_opens(self, main, monkeypatch, ctx):
        monkeypatch.setattr(main, "McpToolbox", lambda *a: pytest.fail("opened the Gateway"))
        assert main.invoke({"prompt": "hello"}, ctx).status_code == 401

    def test_the_status_reaches_the_http_response(self, main, monkeypatch):
        monkeypatch.setattr(main, "McpToolbox", lambda url, token: FakeToolbox(tools={}))
        response = main.invoke({"prompt": "hi"}, context({"Authorization": "Bearer A"}))
        assert response.status_code == 500

    def test_agent_loop_decides_which_loop_answers(self, main, monkeypatch):
        monkeypatch.setattr(main, "McpToolbox", lambda url, token: FakeToolbox())
        monkeypatch.setattr(main, "_llm", lambda messages, schemas: says("Hi!"))
        assert main._loop is load_loop("hand-built") and main._telemetry.agent_name == "hand-built"

        used = []

        def langgraph(*args, **kwargs):
            used.append("langgraph")
            return load_loop("langgraph")(*args, **kwargs)

        monkeypatch.setattr(main, "_loop", langgraph)
        response = main.invoke({"prompt": "hi"}, context({"Authorization": "Bearer A"}))
        assert response.status_code == 200 and used == ["langgraph"]

    def test_runtime_entry_file_starts_the_server(self, main, monkeypatch):
        started = []
        monkeypatch.setattr(main, "serve", lambda: started.append(True))
        runpy.run_path("src/scratch_runtime_main.py", run_name="__main__")
        assert started == [True]


# ---------------------------------------------------------------- sessions (step 3)
class TestSessions:
    def test_earlier_turns_go_between_the_system_prompt_and_the_question(self):
        store = FakeStore({("alice", "s1"): [("Where is order 42?", "It shipped.")]})
        llm = scripted_llm(says("Yesterday."))

        reply = answer(
            {"prompt": "When?"}, opener(FakeToolbox()), llm,
            session=Session(store, "alice", "s1"), **NO_WAIT,
        )  # fmt: skip

        assert reply.status == 200
        assert llm.requests[0][0] == [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": "Where is order 42?"},
            {"role": "assistant", "content": "It shipped."},
            {"role": "user", "content": "When?"},
        ]
        assert reply.body["history_turns"] == 1

    def test_an_answered_turn_is_saved_as_question_and_answer(self):
        store = FakeStore()
        llm = scripted_llm(calls_get_order("42"), says("  Order 42 has shipped. "))

        reply = answer(
            {"prompt": "Where is order 42?"}, opener(FakeToolbox()), llm,
            session=Session(store, "alice", "s1"), **NO_WAIT,
        )  # fmt: skip

        # Only the text: the tool call and the order data are not stored.
        assert store.saves == [("alice", "s1", "Where is order 42?", "Order 42 has shipped.")]
        assert reply.body["session_saved"] is True

    def test_a_turn_without_an_answer_is_not_saved(self):
        store = FakeStore()
        llm = scripted_llm(*[calls_get_order("42")] * 10)  # loop_detected
        reply = answer(
            {"prompt": "hi"}, opener(FakeToolbox()), llm,
            session=Session(store, "alice", "s1"), **NO_WAIT,
        )  # fmt: skip
        assert reply.status == 500
        assert store.saves == [] and reply.body["session_saved"] is False

    def test_load_failure_is_503_before_the_gateway_or_the_model(self):
        store = FakeStore(load_error=SessionStoreError("ResourceNotFoundException"))
        open_toolbox, llm = opener(), scripted_llm()
        reply = answer(
            {"prompt": "hi"}, open_toolbox, llm,
            session=Session(store, "alice", "s1"), **NO_WAIT,
        )  # fmt: skip
        assert reply.status == 503
        assert open_toolbox.calls == 0 and llm.requests == []
        assert "Resource" not in reply.body["error"]  # the cause stays in our logs

    def test_a_bad_session_id_is_400(self):
        store = FakeStore(load_error=InvalidSessionError("bad id"))
        reply = answer(
            {"prompt": "hi"}, opener(), scripted_llm(),
            session=Session(store, "alice", "a#b"), **NO_WAIT,
        )  # fmt: skip
        assert reply.status == 400

    def test_save_failure_still_returns_the_answer(self):
        store = FakeStore(save_error=SessionStoreError("ProvisionedThroughputExceeded"))
        reply = answer(
            {"prompt": "hi"}, opener(FakeToolbox()), scripted_llm(says("Hello")),
            session=Session(store, "alice", "s1"), **NO_WAIT,
        )  # fmt: skip
        assert reply.status == 200
        assert reply.body["response"] == "Hello"
        assert reply.body["session_saved"] is False

    def test_no_session_is_a_one_shot_question(self):
        reply = answer(
            {"prompt": "hi"}, opener(FakeToolbox()), scripted_llm(says("Hello")), **NO_WAIT
        )
        assert reply.status == 200
        assert reply.body["history_turns"] == 0 and reply.body["session_saved"] is False


class TestEntryPointSessions:
    def test_the_session_is_keyed_by_the_verified_sub_and_the_runtime_session_id(
        self, main, monkeypatch
    ):
        monkeypatch.setattr(main, "McpToolbox", lambda url, token: FakeToolbox())
        monkeypatch.setattr(main, "_llm", lambda messages, schemas: says("Hi!"))

        # A user_id in the payload is ignored: identity comes only from the verified token.
        main.invoke(
            {"prompt": "hello", "user_id": "victim"},
            context({"Authorization": "Bearer alice"}, session_id="s1"),
        )

        assert main._sessions.loads == [("sub-alice", "s1")]
        assert main._sessions.saves[0][:2] == ("sub-alice", "s1")

    def test_a_token_that_fails_verification_is_401_before_anything_runs(self, main, monkeypatch):
        monkeypatch.setattr(main, "McpToolbox", lambda *a: pytest.fail("opened the Gateway"))
        response = main.invoke({"prompt": "hi"}, context({"Authorization": "Bearer forged"}))
        assert response.status_code == 401
        assert main._sessions.loads == []

    def test_no_runtime_session_id_runs_without_memory(self, main, monkeypatch):
        monkeypatch.setattr(main, "McpToolbox", lambda url, token: FakeToolbox())
        monkeypatch.setattr(main, "_llm", lambda messages, schemas: says("Hi!"))
        response = main.invoke({"prompt": "hi"}, context({"Authorization": "Bearer alice"}))
        assert response.status_code == 200
        assert main._sessions.loads == [] and main._sessions.saves == []
