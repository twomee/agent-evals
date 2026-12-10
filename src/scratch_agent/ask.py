"""Phase 3, step 1: ask the hand-built loop one question, with the model on Bedrock.

Run from src/ (needs AWS credentials, and MODEL_REGION + MODEL_ID in ../.env):
    uv run --env-file ../.env python -m scratch_agent.ask "What is 17% of 230?"
    uv run --env-file ../.env python -m scratch_agent.ask --no-tools "What is 17% of 230?"

The tools are agent-from-scratch's local ones (get_current_time, calculate), so only the model
moved to AWS. One question costs a fraction of a cent on Nova 2 Lite.
"""

import argparse
import sys
import tempfile
from pathlib import Path

import boto3
from agent_from_scratch.manual.loop import run_agent
from agent_from_scratch.shared.tools import build_registry

from common.config import MissingSettingError, require_env
from scratch_agent.bedrock_llm import bedrock_llm, client_config

TIMEOUT_SECONDS = 60


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="scratch_agent.ask")
    parser.add_argument("question")
    parser.add_argument(
        "--no-tools",
        action="store_true",
        help="send no tools: shows how many input tokens the tool schemas cost",
    )
    args = parser.parse_args(argv)
    try:
        region, model_id = require_env("MODEL_REGION"), require_env("MODEL_ID")
    except MissingSettingError as error:
        sys.exit(str(error))

    client = boto3.client(
        "bedrock-runtime", region_name=region, config=client_config(TIMEOUT_SECONDS)
    )
    with tempfile.TemporaryDirectory() as no_notes:  # search_notes has no notes here
        tools = {} if args.no_tools else build_registry(Path(no_notes))
        result = run_agent(args.question, bedrock_llm(client, model_id), tools)

    for call in result.tool_calls:
        print(f"  tool  {call.name}({call.arguments}) -> {call.result[:80]!r}")
    print(
        f"  stop  {result.stop_reason}, {result.turns} turns, "
        f"{result.input_tokens} in / {result.output_tokens} out tokens"
    )
    print(result.answer or result.error or "")


if __name__ == "__main__":
    main()
