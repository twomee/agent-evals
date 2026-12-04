import importlib
import sys

import pytest

from agent.settings import AgentSettings
from agent.support_agent import (
    MAX_PROMPT_CHARS,
    SYSTEM_PROMPT,
    InvalidRequestError,
    answer,
    build_agent,
    extract_prompt,
)
from common.config import MissingSettingError

SETTINGS = AgentSettings(model_region="il-central-1", model_id="global.amazon.nova-2-lite-v1:0")


class FakeAgent:
    """Stands in for the Strands agent: records prompts, returns a fixed reply."""

    def __init__(self, reply="Your order shipped."):
        self.reply = reply
        self.prompts = []

    def __call__(self, prompt):
        self.prompts.append(prompt)
        return self.reply


class TestSettings:
    def test_reads_model_region_and_id(self, monkeypatch):
        monkeypatch.setenv("MODEL_REGION", "il-central-1")
        monkeypatch.setenv("MODEL_ID", "global.amazon.nova-2-lite-v1:0")

        assert AgentSettings.from_env() == SETTINGS

    @pytest.mark.parametrize("missing", ["MODEL_REGION", "MODEL_ID"])
    def test_missing_setting_fails_loudly(self, monkeypatch, missing):
        monkeypatch.setenv("MODEL_REGION", "il-central-1")
        monkeypatch.setenv("MODEL_ID", "global.amazon.nova-2-lite-v1:0")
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

        result = answer({"prompt": "Where is my order?"}, agent)

        assert result == {"response": "Your order shipped."}
        assert agent.prompts == ["Where is my order?"]

    def test_bad_payload_never_reaches_the_model(self):
        agent = FakeAgent()

        result = answer({"prompt": ""}, agent)

        assert "error" in result
        assert agent.prompts == []


class TestBuildAgent:
    def test_uses_the_configured_model_and_region(self):
        agent = build_agent(SETTINGS)

        assert agent.model.config["model_id"] == SETTINGS.model_id
        assert agent.model.client.meta.region_name == "il-central-1"
        assert agent.system_prompt == SYSTEM_PROMPT
        assert agent.tool_names == []


class TestEntryPoint:
    def test_start_up_fails_without_settings(self, monkeypatch):
        monkeypatch.delenv("MODEL_REGION", raising=False)
        monkeypatch.delenv("MODEL_ID", raising=False)
        sys.modules.pop("agent.main", None)

        with pytest.raises(MissingSettingError):
            importlib.import_module("agent.main")

    def test_invoke_answers_through_the_agent(self, monkeypatch):
        monkeypatch.setenv("MODEL_REGION", SETTINGS.model_region)
        monkeypatch.setenv("MODEL_ID", SETTINGS.model_id)
        sys.modules.pop("agent.main", None)
        main = importlib.import_module("agent.main")
        fake = FakeAgent("Hi!")
        monkeypatch.setattr(main, "_agent", fake)

        assert main.invoke({"prompt": "hello"}) == {"response": "Hi!"}

    def test_serve_listens_on_8080_unless_local_port_is_set(self, monkeypatch):
        monkeypatch.setenv("MODEL_REGION", SETTINGS.model_region)
        monkeypatch.setenv("MODEL_ID", SETTINGS.model_id)
        sys.modules.pop("agent.main", None)
        main = importlib.import_module("agent.main")
        ports = []
        monkeypatch.setattr(main.app, "run", lambda port: ports.append(port))

        monkeypatch.delenv("LOCAL_PORT", raising=False)
        main.serve()
        monkeypatch.setenv("LOCAL_PORT", "8081")
        main.serve()

        assert ports == [8080, 8081]

    def test_runtime_entry_file_starts_the_server(self, monkeypatch):
        # runtime_main.py is what the Runtime runs (EntryPoint). It must import from the zip root.
        import runpy

        monkeypatch.setenv("MODEL_REGION", SETTINGS.model_region)
        monkeypatch.setenv("MODEL_ID", SETTINGS.model_id)
        sys.modules.pop("agent.main", None)
        main = importlib.import_module("agent.main")
        started = []
        monkeypatch.setattr(main, "serve", lambda: started.append(True))

        runpy.run_module("runtime_main", run_name="__main__")

        assert started == [True]
