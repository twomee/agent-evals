import importlib
import json
import sys
from contextlib import nullcontext
from types import SimpleNamespace

import pytest
from fakes import FakeStore, FakeVerifier
from strands import Agent, tool
from strands.models import Model

from common.config import MissingSettingError
from common.sessions import InvalidSessionError, Session, SessionStoreError
from strands_agent.settings import AgentSettings
from strands_agent.support_agent import (
    MAX_PROMPT_CHARS,
    SYSTEM_PROMPT,
    InvalidRequestError,
    answer,
    build_agent,
    extract_prompt,
    gateway_tools,
    looked_up,
)

GATEWAY = "https://example-gateway.test/mcp"
SETTINGS = AgentSettings(
    model_region="il-central-1",
    model_id="global.amazon.nova-2-lite-v1:0",
    gateway_url=GATEWAY,
    sessions_table="sessions",
    sessions_region="eu-central-1",
    cognito_issuer="https://cognito-idp.eu-central-1.amazonaws.com/pool",
    app_client_id="client",
)
ENV = {
    "MODEL_REGION": SETTINGS.model_region,
    "MODEL_ID": SETTINGS.model_id,
    "GATEWAY_URL": GATEWAY,
    "SESSIONS_TABLE": SETTINGS.sessions_table,
    "AWS_REGION": SETTINGS.sessions_region,
    "COGNITO_ISSUER": SETTINGS.cognito_issuer,
    "APP_CLIENT_ID": SETTINGS.app_client_id,
}


class FakeAgent:
    """Stands in for the Strands agent: records prompts, returns a fixed reply."""

    def __init__(self, reply="Your order shipped.", messages=()):
        self.reply = reply
        self.prompts = []
        self.messages = list(messages)

    def __call__(self, prompt):
        self.prompts.append(prompt)
        return self.reply


def opener(agent):
    """An AgentOpener that hands out this fake and records the history of each one opened."""

    def open_agent(history):
        open_agent.histories.append(history)
        return nullcontext(agent)

    open_agent.histories = []
    return open_agent


class TestSettings:
    def test_reads_model_and_gateway(self, monkeypatch):
        for name, value in ENV.items():
            monkeypatch.setenv(name, value)

        assert AgentSettings.from_env() == SETTINGS

    @pytest.mark.parametrize("missing", list(ENV))
    def test_missing_setting_fails_loudly(self, monkeypatch, missing):
        for name, value in ENV.items():
            monkeypatch.setenv(name, value)
        monkeypatch.delenv(missing)

        with pytest.raises(MissingSettingError, match=missing):
            AgentSettings.from_env()


class TestExtractPrompt:
    def test_returns_the_trimmed_prompt(self):
        assert extract_prompt({"prompt": "  Where is my order 123?  "}) == "Where is my order 123?"

    @pytest.mark.parametrize(
        "payload",
        [None, "hi", ["hi"], {}, {"prompt": ""}, {"prompt": "   "}, {"prompt": 42}],
        ids=["none", "string", "list", "no-prompt", "empty", "blank", "not-a-string"],
    )
    def test_rejects_unusable_payloads(self, payload):
        with pytest.raises(InvalidRequestError):
            extract_prompt(payload)

    def test_rejects_prompts_over_the_limit(self):
        with pytest.raises(InvalidRequestError, match=str(MAX_PROMPT_CHARS)):
            extract_prompt({"prompt": "x" * (MAX_PROMPT_CHARS + 1)})


class TestAnswer:
    def test_sends_the_prompt_and_returns_the_reply(self):
        agent = FakeAgent("Your order shipped.\n", lookup_messages())

        result = answer({"prompt": "Where is my order?"}, opener(agent))

        assert result.status == 200
        assert result.body["response"] == "Your order shipped."
        assert agent.prompts == ["Where is my order?"]

    def test_bad_payload_never_opens_an_agent(self):
        open_agent = opener(FakeAgent())

        result = answer({"prompt": ""}, open_agent)

        assert result.status == 400 and "error" in result.body
        assert open_agent.histories == []  # no model call, no Gateway connection


FOUND = '{"ok":true,"order":{"orderId":"124","status":"shipped"}}'
NOT_FOUND = '{"ok":false,"error":"No order 124 found for this user"}'


def lookup_messages(status="success", tool="orders___get_order", text=FOUND):
    """What Strands adds to its messages when the model calls a tool."""
    call = {"toolUse": {"toolUseId": "t1", "name": tool, "input": {"orderId": "124"}}}
    result = {"toolResult": {"toolUseId": "t1", "status": status, "content": [{"text": text}]}}
    return [{"role": "assistant", "content": [call]}, {"role": "user", "content": [result]}]


class TestFreshStatus:
    HISTORY = [("Where is my order 124?", "It is processing.")]

    def ask(self, *agents):
        left, histories = list(agents), []

        def open_agent(history):
            histories.append(history)
            return nullcontext(left.pop(0))

        store = FakeStore({("alice", "s1"): self.HISTORY})
        reply = answer(
            {"prompt": "What's its status?"}, open_agent, session=Session(store, "alice", "s1")
        )
        return reply, store, histories

    def test_a_status_from_memory_is_looked_up_by_a_new_agent_with_the_same_history(self):
        from_memory = FakeAgent("It is processing.")
        checked = FakeAgent("It has been shipped.")
        # Strands keeps the history in the same list as this question's messages.
        old = [{"role": "user", "content": [{"text": "q"}]}] * 2
        from_memory.messages = list(old)
        checked.messages = old + lookup_messages()

        reply, store, histories = self.ask(from_memory, checked)

        assert reply.body["response"] == "It has been shipped."
        assert reply.body["attempts"] == 2
        assert histories[0] == histories[1]  # the second never sees the first one's answer
        # Saved as the customer asked it, without our added instruction.
        assert store.saves == [("alice", "s1", "What's its status?", "It has been shipped.")]

    def test_a_lookup_from_an_earlier_question_does_not_count(self):
        agents = [FakeAgent("It is processing.", lookup_messages()) for _ in range(2)]
        reply, _, _ = self.ask(*agents)  # the history is 2 messages: these are "earlier"
        assert reply.body["status_replaced"] is True
        assert "processing" not in reply.body["response"]

    @pytest.mark.parametrize(
        ("messages", "expected"),
        [
            (lookup_messages(), True),
            (lookup_messages(tool="get_order"), True),
            (lookup_messages(status="error"), False),
            (lookup_messages(text=NOT_FOUND), False),
            (lookup_messages(tool="orders___cancel_order"), False),
            ([{"role": "assistant", "content": [{"text": "hi"}]}], False),
        ],
        ids=["success", "local name", "failed", "no such order", "another tool", "no tool"],
    )
    def test_only_a_successful_get_order_is_a_lookup(self, messages, expected):
        assert looked_up(messages) is expected

    @pytest.mark.parametrize("fails", [False, True])
    def test_reads_what_the_real_strands_loop_writes(self, fails):
        @tool(name="orders___get_order")
        def get_order(orderId: str) -> str:  # noqa: N803 - the Gateway's argument name
            """Look an order up."""
            if fails:
                raise RuntimeError("down")
            return FOUND

        agent = Agent(model=ScriptedModel(), tools=[get_order], callback_handler=None)
        agent("Where is my order 124?")
        assert looked_up(agent.messages) is not fails


class ScriptedModel(Model):
    """A model for the real Strands loop: calls get_order once, then answers."""

    def __init__(self):
        self.calls = 0

    def update_config(self, **config): ...

    def get_config(self):
        return {}

    def structured_output(self, *args, **kwargs):
        raise NotImplementedError

    async def stream(self, *args, **kwargs):
        self.calls += 1
        yield {"messageStart": {"role": "assistant"}}
        if self.calls == 1:
            call = {"toolUse": {"toolUseId": "t1", "name": "orders___get_order"}}
            yield {"contentBlockStart": {"start": call}}
            yield {"contentBlockDelta": {"delta": {"toolUse": {"input": '{"orderId": "124"}'}}}}
        else:
            yield {"contentBlockDelta": {"delta": {"text": "Done."}}}
        yield {"contentBlockStop": {}}
        yield {"messageStop": {"stopReason": "tool_use" if self.calls == 1 else "end_turn"}}


class TestSessions:
    QUESTION = {"prompt": "What's in it?"}

    def ask(self, store, agent=None):
        open_agent = opener(agent or FakeAgent("A book."))
        return answer(self.QUESTION, open_agent, session=Session(store, "alice", "s1")), open_agent

    def test_the_agent_opens_with_this_sessions_earlier_turns(self):
        store = FakeStore(
            {
                ("alice", "s1"): [("Where is order 42?", "It shipped.")],
                ("bob", "s1"): [("Where is order 7?", "Cancelled.")],
            }
        )
        reply, open_agent = self.ask(store)

        assert open_agent.histories == [
            [
                {"role": "user", "content": "Where is order 42?"},
                {"role": "assistant", "content": "It shipped."},
            ]
        ]
        assert reply.body["history_turns"] == 1

    def test_the_turn_is_saved_as_question_and_answer(self):
        store = FakeStore()
        reply, _ = self.ask(store)
        assert store.saves == [("alice", "s1", "What's in it?", "A book.")]
        assert reply.body["session_saved"] is True

    def test_an_empty_answer_is_not_saved(self):
        store = FakeStore()
        reply, _ = self.ask(store, FakeAgent("  "))
        assert store.saves == [] and reply.body["session_saved"] is False

    @pytest.mark.parametrize(
        ("error", "status"),
        [(SessionStoreError("down"), 503), (InvalidSessionError("bad id"), 400)],
    )
    def test_a_history_that_cannot_be_loaded_opens_no_agent(self, error, status):
        reply, open_agent = self.ask(FakeStore(load_error=error))
        assert reply.status == status and open_agent.histories == []

    def test_a_turn_that_cannot_be_saved_still_answers(self):
        reply, _ = self.ask(FakeStore(save_error=SessionStoreError("throttled")))
        assert reply.status == 200 and reply.body["response"] == "A book."
        assert reply.body["session_saved"] is False


class TestSystemPrompt:
    def test_never_asks_who_the_customer_is(self):
        # The first eval case: the agent asked for name/email. Identity comes from the token.
        assert "Never ask for their name, email" in SYSTEM_PROMPT

    def test_never_claims_a_lookup_it_did_not_make(self):
        assert "Never invent order details or claim a lookup" in SYSTEM_PROMPT


class TestGatewayTools:
    def test_calls_the_gateway_with_the_customers_own_token(self, monkeypatch):
        import strands_agent.support_agent as support_agent

        calls = []
        monkeypatch.setattr(support_agent, "MCPClient", lambda **kwargs: calls.append(kwargs))

        gateway_tools(GATEWAY, "Bearer customer-a")

        assert calls == [{"url": GATEWAY, "headers": {"Authorization": "Bearer customer-a"}}]

    def test_builds_a_real_client_without_connecting(self):
        # Creating the client opens no connection: the agent connects on first use.
        assert gateway_tools(GATEWAY, "Bearer customer-a") is not None


class TestBuildAgent:
    def test_uses_the_configured_model_region_and_tools(self):
        agent = build_agent(SETTINGS, tools=[], history=[])

        assert agent.model.config["model_id"] == SETTINGS.model_id
        assert agent.model.client.meta.region_name == "il-central-1"
        assert agent.system_prompt == SYSTEM_PROMPT
        assert agent.tool_names == []

    def test_earlier_turns_reach_strands_as_content_blocks_and_only_once(self):
        history = [{"role": "user", "content": "q"}, {"role": "assistant", "content": "a"}]
        agent = build_agent(SETTINGS, tools=[], history=history)

        assert agent.messages == [
            {"role": "user", "content": [{"text": "q"}]},
            {"role": "assistant", "content": [{"text": "a"}]},
        ]
        assert agent._session_manager is None  # a second memory would send every turn twice


@pytest.fixture
def main(monkeypatch):
    for name, value in ENV.items():
        monkeypatch.setenv(name, value)
    sys.modules.pop("strands_agent.main", None)
    module = importlib.import_module("strands_agent.main")
    monkeypatch.setattr(module, "_verifier", FakeVerifier())
    monkeypatch.setattr(module, "_sessions", FakeStore())
    return module


def context(headers, session_id=None):
    return SimpleNamespace(request_headers=headers, session_id=session_id)


def body(response):
    return json.loads(response.body)


class TestEntryPoint:
    def test_start_up_fails_without_settings(self, monkeypatch):
        for name in ENV:
            monkeypatch.delenv(name, raising=False)
        sys.modules.pop("strands_agent.main", None)

        with pytest.raises(MissingSettingError):
            importlib.import_module("strands_agent.main")

    def test_each_request_gets_an_agent_with_its_own_customers_token(self, main, monkeypatch):
        built = []

        def fake_build(settings, tools, history):
            built.append(tools)
            return nullcontext(FakeAgent("Hi!"))

        monkeypatch.setattr(main, "gateway_tools", lambda url, auth: (url, auth))
        monkeypatch.setattr(main, "build_agent", fake_build)

        first = main.invoke({"prompt": "hello"}, context({"Authorization": "Bearer A"}))
        assert first.status_code == 200 and body(first)["response"] == "Hi!"
        main.invoke({"prompt": "hello"}, context({"authorization": "Bearer B"}))

        # Two customers, two agents, each holding only its own customer's token.
        assert built == [[(GATEWAY, "Bearer A")], [(GATEWAY, "Bearer B")]]

    @pytest.mark.parametrize(
        "ctx", [None, context(None), context({}), context({"Authorization": "  "})]
    )
    def test_no_token_is_refused_before_any_agent_is_built(self, main, monkeypatch, ctx):
        monkeypatch.setattr(main, "build_agent", lambda *a, **k: pytest.fail("built an agent"))

        response = main.invoke({"prompt": "hello"}, ctx)
        assert response.status_code == 401 and body(response) == {"error": "not authorized"}

    def test_a_token_that_fails_verification_is_401_before_anything_runs(self, main, monkeypatch):
        monkeypatch.setattr(main, "build_agent", lambda *a, **k: pytest.fail("built an agent"))
        ctx = context({"Authorization": "Bearer forged"}, session_id="s1")
        assert main.invoke({"prompt": "hi"}, ctx).status_code == 401
        assert main._sessions.loads == []

    def test_the_session_is_keyed_by_the_verified_sub_and_the_runtime_session_id(
        self, main, monkeypatch
    ):
        monkeypatch.setattr(main, "gateway_tools", lambda url, auth: None)
        monkeypatch.setattr(main, "build_agent", lambda *a, **k: nullcontext(FakeAgent("Hi!")))
        # A user_id in the payload is ignored: identity comes only from the verified token.
        payload = {"prompt": "hello", "user_id": "victim"}

        main.invoke(payload, context({"Authorization": "Bearer alice"}, session_id="s1"))
        assert main._sessions.loads == [("sub-alice", "s1")]
        assert main._sessions.saves == [("sub-alice", "s1", "hello", "Hi!")]

        main.invoke(payload, context({"Authorization": "Bearer alice"}))  # no session id
        assert len(main._sessions.loads) == len(main._sessions.saves) == 1

    def test_the_status_reaches_the_http_response(self, main):
        ctx = context({"Authorization": "Bearer A"})
        assert main.invoke({"prompt": ""}, ctx).status_code == 400

    def test_serve_listens_on_8080_unless_local_port_is_set(self, main, monkeypatch):
        ports = []
        monkeypatch.setattr(main.app, "run", lambda port: ports.append(port))

        monkeypatch.delenv("LOCAL_PORT", raising=False)
        main.serve()
        monkeypatch.setenv("LOCAL_PORT", "8081")
        main.serve()

        assert ports == [8080, 8081]

    def test_runtime_entry_file_starts_the_server(self, main, monkeypatch):
        # runtime_main.py is what the Runtime runs (EntryPoint). It must import from the zip root.
        import runpy

        started = []
        monkeypatch.setattr(main, "serve", lambda: started.append(True))

        runpy.run_module("runtime_main", run_name="__main__")

        assert started == [True]
