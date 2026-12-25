"""What both support agents share: the prompt, the request checks, and reading the caller's token.

The Strands agent (src/strands_agent) and the hand-built loop (src/scratch_agent) must differ
only in how they run the loop. Same prompt, same input rules, same auth handling: otherwise the
eval compares two prompts, not two loops.
"""

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

MAX_PROMPT_CHARS = 2000

SYSTEM_PROMPT = """You are the support assistant of an online shop.
Answer questions about the customer's orders. Be short and polite.

The customer is already signed in and identified. Never ask for their name, email, account
or any other detail to prove who they are: you can only ever see their own orders.
To answer about an order, call the get_order tool with the order ID the customer gave.
If they gave no order ID, ask for it. If the tool finds no order, say so plainly.
Only state order details the tool returned. Never invent order details or claim a lookup
you did not make."""


@dataclass(frozen=True)
class Reply:
    """What goes back to the caller: an HTTP status and a JSON body."""

    status: int
    body: dict[str, Any] = field(default_factory=dict)


class InvalidRequestError(ValueError):
    """The request payload can't be answered as sent. The message is safe to show the caller."""


def extract_prompt(payload: Any) -> str:
    """Validate the request before any model call, so bad input costs nothing."""
    if not isinstance(payload, dict):
        raise InvalidRequestError("payload must be a JSON object")
    prompt = payload.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        raise InvalidRequestError('payload needs a non-empty "prompt" string')
    if len(prompt) > MAX_PROMPT_CHARS:
        raise InvalidRequestError(f"prompt is longer than {MAX_PROMPT_CHARS} characters")
    return prompt.strip()


def authorization_header(headers: Mapping[str, str] | None) -> str | None:
    """The Authorization header the Runtime forwarded, or None if it is missing or blank."""
    # Header names are case-insensitive; don't depend on how the Runtime spells it.
    value = next((v for k, v in (headers or {}).items() if k.lower() == "authorization"), None)
    return value if value and value.strip() else None


def bearer_token(authorization: str) -> str:
    """'Bearer abc' -> 'abc'. A client that adds 'Bearer ' itself needs the bare token."""
    scheme, _, token = authorization.strip().partition(" ")
    return token.strip() if scheme.lower() == "bearer" and token.strip() else authorization.strip()
