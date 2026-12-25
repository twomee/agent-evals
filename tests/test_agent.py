import importlib
import sys
from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from common.config import MissingSettingError
from strands_agent.settings import AgentSettings
from strands_agent.support_agent import (
    MAX_PROMPT_CHARS,
    SYSTEM_PROMPT,
    InvalidRequestError,
    answer,
    build_agent,
    extract_prompt,
    gateway_tools,
)

GATEWAY = "https://example-gateway.test/mcp"
SETTINGS = AgentSettings(
    model_region="il-central-1", model_id="global.amazon.nova-2-lite-v1:0", gateway_url=GATEWAY
)
ENV = {"MODEL_REGION": SETTINGS.model_region, "MODEL_ID": SETTINGS.model_id, "GATEWAY_URL": GATEWAY}


class FakeAgent:
    """Stands in for the Strands agent: records prompts, returns a fixed reply."""

    def __init__(self, reply="Your order shipped."):
        self.reply = reply
        self.prompts = []

    def __call__(self, prompt):
        self.prompts.append(prompt)
        return self.reply


def opener(agent):
    """An AgentOpener that hands out this fake and counts how often an agent was opened."""

    def open_agent():
        open_agent.opened += 1
        return nullcontext(agent)

    open_agent.opened = 0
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
        agent = FakeAgent("Your order shipped.\n")

        result = answer({"prompt": "Where is my order?"}, opener(agent))

        assert result == {"response": "Your order shipped."}
        assert agent.prompts == ["Where is my order?"]

    def test_bad_payload_never_opens_an_agent(self):
        open_agent = opener(FakeAgent())

        result = answer({"prompt": ""}, open_agent)

        assert "error" in result
        assert open_agent.opened == 0  # no model call, no Gateway connection


class TestSystemPrompt:
    # strict: when the good prompt is back, this mark itself fails the build until it is removed.
    @pytest.mark.xfail(reason="#26 step 5: a worse prompt, on purpose", strict=True)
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
        agent = build_agent(SETTINGS, tools=[])

        assert agent.model.config["model_id"] == SETTINGS.model_id
        assert agent.model.client.meta.region_name == "il-central-1"
        assert agent.system_prompt == SYSTEM_PROMPT
        assert agent.tool_names == []


@pytest.fixture
def main(monkeypatch):
    for name, value in ENV.items():
        monkeypatch.setenv(name, value)
    sys.modules.pop("strands_agent.main", None)
    return importlib.import_module("strands_agent.main")


def context(headers):
    return SimpleNamespace(request_headers=headers)


class TestEntryPoint:
    def test_start_up_fails_without_settings(self, monkeypatch):
        for name in ENV:
            monkeypatch.delenv(name, raising=False)
        sys.modules.pop("strands_agent.main", None)

        with pytest.raises(MissingSettingError):
            importlib.import_module("strands_agent.main")

    def test_each_request_gets_an_agent_with_its_own_customers_token(self, main, monkeypatch):
        built = []

        def fake_build(settings, tools):
            built.append(tools)
            return nullcontext(FakeAgent("Hi!"))

        monkeypatch.setattr(main, "gateway_tools", lambda url, auth: (url, auth))
        monkeypatch.setattr(main, "build_agent", fake_build)

        assert main.invoke({"prompt": "hello"}, context({"Authorization": "Bearer A"})) == {
            "response": "Hi!"
        }
        main.invoke({"prompt": "hello"}, context({"authorization": "Bearer B"}))

        # Two customers, two agents, each holding only its own customer's token.
        assert built == [[(GATEWAY, "Bearer A")], [(GATEWAY, "Bearer B")]]

    @pytest.mark.parametrize(
        "ctx", [None, context(None), context({}), context({"Authorization": "  "})]
    )
    def test_no_token_is_refused_before_any_agent_is_built(self, main, monkeypatch, ctx):
        monkeypatch.setattr(main, "build_agent", lambda *a, **k: pytest.fail("built an agent"))

        assert main.invoke({"prompt": "hello"}, ctx) == {"error": "not authorized"}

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
