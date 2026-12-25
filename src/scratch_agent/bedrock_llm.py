"""The loop's model call on Bedrock: an adapter, so the loop itself doesn't change.

agent-from-scratch's loop calls `llm(messages, tool_schemas)` and reads Ollama's reply shape.
This module speaks Bedrock's Converse API on one side and that shape on the other:

    loop --(Ollama-shaped messages)--> to_converse() --> bedrock.converse()
    loop <--(Ollama-shaped reply)----- from_converse() <--'

Three differences it has to bridge:
- **The system prompt** is a separate `system` field in Converse, not a message.
- **Content** is a list of blocks (text, toolUse, toolResult) in Converse, a string in Ollama.
- **Call ids.** Converse links each tool result to its call with a `toolUseId`. Ollama has no
  ids: a result belongs to a call by its position. So the reply's calls keep Converse's id
  (an extra "id" key the loop ignores and keeps in the history), and each tool message is
  matched to the next call that has no result yet.

Retries happen in one place only: boto3 (standard mode). Two retry layers multiply: 3 x 3
attempts is 9 calls for one turn. So don't wrap this llm in agent-from-scratch's with_retries.
"""

from collections import deque
from typing import Any

from agent_from_scratch.manual.llm import LLMError
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError, ConnectionError, ReadTimeoutError

# Bedrock error codes worth sending again: busy or broken now, maybe not in a moment.
RETRYABLE_CODES = {
    "ThrottlingException",
    "ServiceUnavailableException",
    "InternalServerException",
    "ModelNotReadyException",
    "ModelTimeoutException",
}

# A reply that stopped for these reasons is not an answer: the text is cut or was blocked.
NOT_AN_ANSWER = {"max_tokens", "guardrail_intervened", "content_filtered"}

DEFAULT_MAX_TOKENS = 1024


def client_config(timeout_seconds: float) -> Config:
    """boto3 retries temporary errors itself (standard mode, 3 attempts in all)."""
    return Config(read_timeout=timeout_seconds, retries={"mode": "standard", "max_attempts": 3})


class HistoryError(ValueError):
    """The messages can't be turned into a valid Converse conversation. A bug in the caller."""


def to_tool_config(schemas: list[dict]) -> dict:
    """Ollama tool schemas -> Converse toolConfig. Same name, description and JSON Schema."""
    return {
        "tools": [
            {
                "toolSpec": {
                    "name": s["function"]["name"],
                    "description": s["function"].get("description") or s["function"]["name"],
                    "inputSchema": {"json": s["function"].get("parameters") or {"type": "object"}},
                }
            }
            for s in schemas
        ]
    }


def to_converse(messages: list[dict]) -> tuple[list[dict], list[dict]]:
    """Ollama-shaped history -> (system blocks, Converse messages)."""
    system: list[dict] = []
    converse: list[dict] = []
    waiting: deque[str] = deque()  # ids of calls that have no result yet, in order

    def add(role: str, block: dict) -> None:
        # Converse wants user and assistant to alternate, so several tool results (or a tool
        # result and the next question) go into ONE user message.
        if converse and converse[-1]["role"] == role:
            converse[-1]["content"].append(block)
        else:
            converse.append({"role": role, "content": [block]})

    for turn, message in enumerate(messages):
        role, text = message["role"], message.get("content") or ""
        if role == "system":
            system.append({"text": text})
        elif role == "user":
            add("user", {"text": text})
        elif role == "assistant":
            if waiting:
                raise HistoryError("a new model turn started before every tool call had a result")
            if text:  # Converse rejects an empty text block
                add("assistant", {"text": text})
            for index, call in enumerate(message.get("tool_calls") or []):
                call_id = call.get("id") or f"call-{turn}-{index}"
                waiting.append(call_id)
                function = call["function"]
                block = {"toolUseId": call_id, "name": function["name"]}
                block["input"] = function.get("arguments") or {}
                add("assistant", {"toolUse": block})
        elif role == "tool":
            if not waiting:
                raise HistoryError("a tool result with no tool call in front of it")
            add(
                "user",
                {"toolResult": {"toolUseId": waiting.popleft(), "content": [{"text": text}]}},
            )
        else:
            raise HistoryError(f"unknown role {role!r}")
    return system, converse


def from_converse(response: dict) -> dict:
    """Converse reply -> the Ollama shape the loop reads: message, tool_calls, token counts."""
    stop = response.get("stopReason")
    if stop in NOT_AN_ANSWER:
        # Returning the cut text would make the loop treat half an answer as the answer.
        raise LLMError(f"the model stopped with {stop!r}: no complete reply")
    try:
        blocks = response["output"]["message"]["content"]
    except (KeyError, TypeError) as error:
        raise LLMError("Bedrock returned no output message") from error

    text = "".join(b["text"] for b in blocks if "text" in b)
    calls = [
        {
            "id": b["toolUse"]["toolUseId"],
            "function": {
                "name": b["toolUse"]["name"],
                "arguments": b["toolUse"].get("input") or {},
            },
        }
        for b in blocks
        if "toolUse" in b
    ]
    message: dict[str, Any] = {"role": "assistant", "content": text}
    if calls:
        message["tool_calls"] = calls
    usage = response.get("usage") or {}
    return {
        "message": message,
        "prompt_eval_count": usage.get("inputTokens", 0),
        "eval_count": usage.get("outputTokens", 0),
        "prompt_eval_cached_count": usage.get("cacheReadInputTokens", 0),
    }


def as_llm_error(error: ClientError | BotoCoreError, model_id: str) -> LLMError:
    """What boto3 raised, as the one error type the agent knows."""
    if isinstance(error, ClientError):
        code = error.response.get("Error", {}).get("Code", "")
        # The message names the model and the code, never the prompt.
        return LLMError(f"Bedrock {code} for {model_id}", retryable=code in RETRYABLE_CODES)
    if isinstance(error, (ReadTimeoutError, ConnectionError)):
        return LLMError(f"cannot reach Bedrock for {model_id}: {error}", retryable=True)
    # credentials, region, bad parameters...
    return LLMError(f"Bedrock call failed for {model_id}: {error}")


def bedrock_llm(client: Any, model_id: str, *, max_tokens: int = DEFAULT_MAX_TOKENS):
    """An llm(messages, tool_schemas) for the loop, backed by Bedrock Converse.

    client: a boto3 "bedrock-runtime" client (built with client_config()), or a fake in tests.
    """

    def llm(messages: list[dict], schemas: list[dict]) -> dict:
        system, converse = to_converse(messages)
        request: dict[str, Any] = {
            "modelId": model_id,
            "messages": converse,
            "inferenceConfig": {"maxTokens": max_tokens, "temperature": 0},
        }
        if system:
            request["system"] = system
        if schemas:
            request["toolConfig"] = to_tool_config(schemas)
        try:
            response = client.converse(**request)
        except (ClientError, BotoCoreError) as error:
            raise as_llm_error(error, model_id) from error
        return from_converse(response)

    return llm
