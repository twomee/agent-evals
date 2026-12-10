import pytest
from agent_from_scratch.manual.llm import LLMError
from agent_from_scratch.manual.loop import run_agent
from agent_from_scratch.shared.tools import Tool
from botocore.exceptions import ClientError, ReadTimeoutError

from scratch_agent.bedrock_llm import (
    HistoryError,
    bedrock_llm,
    client_config,
    from_converse,
    to_converse,
    to_tool_config,
)

MODEL = "global.amazon.nova-2-lite-v1:0"
ORDER_SCHEMA = {
    "type": "function",
    "function": {
        "name": "get_order",
        "description": "Get one order by its id.",
        "parameters": {
            "type": "object",
            "properties": {"orderId": {"type": "string"}},
            "required": ["orderId"],
        },
    },
}


def reply(*blocks, stop="end_turn", usage=None):
    return {
        "output": {"message": {"role": "assistant", "content": list(blocks)}},
        "stopReason": stop,
        "usage": usage or {"inputTokens": 10, "outputTokens": 2},
    }


def tool_use(call_id, name, args):
    return {"toolUse": {"toolUseId": call_id, "name": name, "input": args}}


class FakeBedrock:
    """Stands in for boto3's bedrock-runtime client: records requests, returns scripted replies."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.requests = []

    def converse(self, **request):
        self.requests.append(request)
        item = self.replies.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def client_error(code):
    return ClientError({"Error": {"Code": code, "Message": "x"}}, "Converse")


# ---------------------------------------------------------------- messages -> Converse
def test_system_prompt_moves_to_its_own_field():
    system, messages = to_converse(
        [{"role": "system", "content": "Be short."}, {"role": "user", "content": "hi"}]
    )
    assert system == [{"text": "Be short."}]
    assert messages == [{"role": "user", "content": [{"text": "hi"}]}]


def test_tool_results_are_linked_to_their_calls_by_id():
    _, messages = to_converse(
        [
            {"role": "user", "content": "orders A and B?"},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {"id": "t1", "function": {"name": "get_order", "arguments": {"orderId": "A"}}},
                    {"id": "t2", "function": {"name": "get_order", "arguments": {"orderId": "B"}}},
                ],
            },
            {"role": "tool", "tool_name": "get_order", "content": "A: shipped"},
            {"role": "tool", "tool_name": "get_order", "content": "B: packed"},
        ]
    )
    assistant, results = messages[1], messages[2]
    # No empty text block (Converse rejects one), only the two calls.
    assert [b["toolUse"]["toolUseId"] for b in assistant["content"]] == ["t1", "t2"]
    # Both results in ONE user message, each with its call's id, in order.
    assert results["role"] == "user"
    assert [b["toolResult"]["toolUseId"] for b in results["content"]] == ["t1", "t2"]
    assert results["content"][1]["toolResult"]["content"] == [{"text": "B: packed"}]


def test_calls_without_ids_get_one_so_results_still_match():
    _, messages = to_converse(
        [
            {"role": "user", "content": "q"},
            {"role": "assistant", "tool_calls": [{"function": {"name": "get_order"}}]},
            {"role": "tool", "content": "r"},
        ]
    )
    call_id = messages[1]["content"][0]["toolUse"]["toolUseId"]
    assert messages[2]["content"][0]["toolResult"]["toolUseId"] == call_id
    assert messages[1]["content"][0]["toolUse"]["input"] == {}


def test_a_tool_result_with_no_call_is_a_bug():
    with pytest.raises(HistoryError):
        to_converse([{"role": "user", "content": "q"}, {"role": "tool", "content": "r"}])


def test_a_model_turn_before_all_results_is_a_bug():
    with pytest.raises(HistoryError):
        to_converse(
            [
                {"role": "user", "content": "q"},
                {"role": "assistant", "tool_calls": [{"function": {"name": "get_order"}}]},
                {"role": "assistant", "content": "done"},
            ]
        )


def test_unknown_role_is_a_bug():
    with pytest.raises(HistoryError):
        to_converse([{"role": "developer", "content": "q"}])


def test_tool_schemas_keep_name_description_and_parameters():
    [spec] = to_tool_config([ORDER_SCHEMA])["tools"]
    assert spec["toolSpec"]["name"] == "get_order"
    assert spec["toolSpec"]["description"] == "Get one order by its id."
    assert spec["toolSpec"]["inputSchema"]["json"]["required"] == ["orderId"]


# ---------------------------------------------------------------- Converse -> Ollama shape
def test_reply_with_tool_calls_keeps_their_ids():
    out = from_converse(
        reply({"text": "Let me check."}, tool_use("t1", "get_order", {"orderId": "A"}))
    )
    assert out["message"]["content"] == "Let me check."
    assert out["message"]["tool_calls"] == [
        {"id": "t1", "function": {"name": "get_order", "arguments": {"orderId": "A"}}}
    ]
    assert (out["prompt_eval_count"], out["eval_count"]) == (10, 2)


def test_plain_answer_has_no_tool_calls_key():
    out = from_converse(reply({"text": "Shipped."}))
    assert "tool_calls" not in out["message"]


@pytest.mark.parametrize("stop", ["max_tokens", "guardrail_intervened", "content_filtered"])
def test_a_cut_or_blocked_reply_is_an_error_not_an_answer(stop):
    with pytest.raises(LLMError, match=stop):
        from_converse(reply({"text": "Your order is"}, stop=stop))


def test_a_reply_without_output_is_an_error():
    with pytest.raises(LLMError):
        from_converse({"stopReason": "end_turn"})


# ---------------------------------------------------------------- the llm function
def test_request_has_model_system_tools_and_temperature_zero():
    fake = FakeBedrock(reply({"text": "hi"}))
    llm = bedrock_llm(fake, MODEL, max_tokens=50)
    llm([{"role": "system", "content": "S"}, {"role": "user", "content": "q"}], [ORDER_SCHEMA])
    [request] = fake.requests
    assert request["modelId"] == MODEL
    assert request["system"] == [{"text": "S"}]
    assert request["inferenceConfig"] == {"maxTokens": 50, "temperature": 0}
    assert request["toolConfig"]["tools"][0]["toolSpec"]["name"] == "get_order"


def test_no_tools_means_no_tool_config():
    fake = FakeBedrock(reply({"text": "hi"}))
    bedrock_llm(fake, MODEL)([{"role": "user", "content": "q"}], [])
    assert "toolConfig" not in fake.requests[0]
    assert "system" not in fake.requests[0]


@pytest.mark.parametrize(
    ("code", "retryable"),
    [
        ("ThrottlingException", True),
        ("ValidationException", False),
        ("AccessDeniedException", False),
    ],
)
def test_bedrock_errors_become_llm_errors(code, retryable):
    llm = bedrock_llm(FakeBedrock(client_error(code)), MODEL)
    with pytest.raises(LLMError, match=code) as caught:
        llm([{"role": "user", "content": "secret prompt"}], [])
    assert caught.value.retryable is retryable
    assert "secret prompt" not in str(caught.value)


def test_a_timeout_is_retryable():
    llm = bedrock_llm(FakeBedrock(ReadTimeoutError(endpoint_url="https://bedrock")), MODEL)
    with pytest.raises(LLMError) as caught:
        llm([{"role": "user", "content": "q"}], [])
    assert caught.value.retryable


def test_boto3_does_the_retries():
    config = client_config(30)
    assert config.retries == {"mode": "standard", "max_attempts": 3}
    assert config.read_timeout == 30


# ---------------------------------------------------------------- the real loop, unchanged
def test_the_hand_built_loop_runs_on_bedrock_unchanged():
    fake = FakeBedrock(
        reply(tool_use("t1", "get_order", {"orderId": "A"}), stop="tool_use"),
        reply({"text": "Order A shipped."}, usage={"inputTokens": 30, "outputTokens": 4}),
    )
    tools = {"get_order": Tool(lambda orderId: f"{orderId}: shipped", ORDER_SCHEMA)}

    result = run_agent("Where is order A?", bedrock_llm(fake, MODEL), tools)

    assert result.stop_reason == "answered"
    assert result.answer == "Order A shipped."
    assert [c.name for c in result.tool_calls] == ["get_order"]
    assert (result.input_tokens, result.output_tokens) == (40, 6)
    # The second request carries the result, linked to the call by Converse's own id.
    second = fake.requests[1]["messages"]
    assert second[-1]["content"][0]["toolResult"] == {
        "toolUseId": "t1",
        "content": [{"text": "A: shipped"}],
    }


# ---------------------------------------------------------------- the local run script
def test_ask_runs_the_loop_with_bedrock_and_local_tools(monkeypatch, capsys):
    from scratch_agent import ask

    fake = FakeBedrock(
        reply(tool_use("t1", "calculate", {"expression": "0.17 * 230"}), stop="tool_use"),
        reply({"text": "39.1"}),
    )
    monkeypatch.setenv("MODEL_REGION", "il-central-1")
    monkeypatch.setenv("MODEL_ID", MODEL)
    monkeypatch.setattr(ask.boto3, "client", lambda *a, **k: fake)

    ask.main(["What is 17% of 230?"])

    out = capsys.readouterr().out
    assert "calculate({'expression': '0.17 * 230'}) -> '39.1" in out
    assert "answered, 2 turns" in out


def test_ask_with_no_tools_sends_no_tool_config(monkeypatch, capsys):
    from scratch_agent import ask

    fake = FakeBedrock(reply({"text": "39.1"}))
    monkeypatch.setenv("MODEL_REGION", "il-central-1")
    monkeypatch.setenv("MODEL_ID", MODEL)
    monkeypatch.setattr(ask.boto3, "client", lambda *a, **k: fake)

    ask.main(["--no-tools", "What is 17% of 230?"])

    assert "toolConfig" not in fake.requests[0]
    assert "answered, 1 turns" in capsys.readouterr().out


def test_ask_without_settings_exits_with_the_missing_name(monkeypatch):
    from scratch_agent import ask

    monkeypatch.delenv("MODEL_REGION", raising=False)
    with pytest.raises(SystemExit, match="MODEL_REGION"):
        ask.main(["q"])
