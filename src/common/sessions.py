"""Session memory for both agents: earlier turns of a conversation, in DynamoDB.

The model is stateless. A session "remembers" only because we load its earlier turns and send
them again. One store for both agents, so an eval compares two loops, not two memories.
Decided in Phase 3, step 3 (see DECISIONS.md):

- One item per TURN (question + answer together): a history can never end with a question
  that has no answer, and a turn is one write.
- Only the user's text and the final answer. No tool calls or results: no order data stored,
  and the order status is fetched fresh every time.
- Keys: PK = USER#<sub>, SK = SESSION#<session id>#<time>. The user is part of the key, so a
  read can only ever reach that user's rows: knowing someone's session id gets you an empty,
  new session of your own, not their conversation (IDOR closed by the key, not by a check).
- The most recent MAX_TURNS turns are sent. Input per request grows with every turn sent, and
  a whole session's cost grows with the square of its length, so the cap is what bounds it.
- Every turn expires (DynamoDB TTL). TTL deletes lazily, so reads also skip expired turns.

Narrower than agent-from-scratch's Store Protocol on purpose: no facts, no per-message append.
"""

import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

from boto3.dynamodb.conditions import Key
from botocore.exceptions import BotoCoreError, ClientError

logger = logging.getLogger(__name__)

MAX_TURNS = 10
TTL_DAYS = 7
# AgentCore session ids are letters, digits and dashes. Anything else (above all "#", the key
# separator) could reach another session's rows through the SK prefix: refuse, never escape.
SESSION_ID = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
NS_PER_SECOND = 1_000_000_000


class InvalidSessionError(ValueError):
    """The user or session id can't be used as a key. The caller's fault: 400."""


class SessionStoreError(Exception):
    """DynamoDB failed or refused. The message is for our logs only."""


class SessionStore(Protocol):
    def load(self, user_id: str, session_id: str) -> list[dict]:
        """The session's most recent turns as chat messages, oldest first."""
        ...

    def save_turn(self, user_id: str, session_id: str, question: str, answer: str) -> None: ...


@dataclass(frozen=True)
class Session:
    """Whose conversation this is. user_id comes from the VERIFIED token, never the payload."""

    store: SessionStore
    user_id: str
    session_id: str

    def history(self) -> list[dict]:
        return self.store.load(self.user_id, self.session_id)

    def save(self, question: str, answer: str) -> bool:
        """False if it couldn't be saved. The answer was already produced and paid for, so it
        still goes back to the customer: only the next question won't remember this turn."""
        try:
            self.store.save_turn(self.user_id, self.session_id, question, answer)
        except SessionStoreError as error:
            logger.error("session save failed, the answer still goes back: %s", error)
            return False
        return True


class DynamoSessionStore:
    def __init__(
        self,
        table: Any,  # a boto3 DynamoDB Table resource
        *,
        max_turns: int = MAX_TURNS,
        ttl_days: int = TTL_DAYS,
        now_ns: Callable[[], int] = time.time_ns,
    ):
        self._table = table
        self._max_turns = max_turns
        self._ttl_seconds = ttl_days * 24 * 60 * 60
        self._now_ns = now_ns

    def load(self, user_id: str, session_id: str) -> list[dict]:
        pk, prefix = _keys(user_id, session_id)
        try:
            response = self._table.query(
                KeyConditionExpression=Key("PK").eq(pk) & Key("SK").begins_with(prefix),
                ScanIndexForward=False,  # newest first, so Limit keeps the most recent turns
                Limit=self._max_turns,
                # The next question often comes seconds after the last answer was saved. An
                # eventually consistent read could miss that turn; this one can't.
                ConsistentRead=True,
            )
        except (ClientError, BotoCoreError) as error:
            raise SessionStoreError(f"load failed: {_reason(error)}") from error

        now = self._now_ns() // NS_PER_SECOND
        messages: list[dict] = []
        for item in reversed(response.get("Items", [])):
            if int(item["expires_at"]) <= now:  # expired, not deleted yet
                continue
            messages.append({"role": "user", "content": item["question"]})
            messages.append({"role": "assistant", "content": item["answer"]})
        return messages

    def save_turn(self, user_id: str, session_id: str, question: str, answer: str) -> None:
        pk, prefix = _keys(user_id, session_id)
        now_ns = self._now_ns()
        try:
            self._table.put_item(
                Item={
                    "PK": pk,
                    # Zero-padded time: the sort key orders turns by when they were saved.
                    "SK": f"{prefix}{now_ns:020d}",
                    "question": question,
                    "answer": answer,
                    "expires_at": now_ns // NS_PER_SECOND + self._ttl_seconds,
                },
                # Never replace a turn, even if two saves land on the same nanosecond.
                ConditionExpression="attribute_not_exists(SK)",
            )
        except (ClientError, BotoCoreError) as error:
            raise SessionStoreError(f"save failed: {_reason(error)}") from error


def _keys(user_id: str, session_id: str) -> tuple[str, str]:
    if not user_id:
        raise InvalidSessionError("no user id")
    if not SESSION_ID.fullmatch(session_id):
        raise InvalidSessionError("session id must be 1-128 letters, digits, '-' or '_'")
    return f"USER#{user_id}", f"SESSION#{session_id}#"


def _reason(error: Exception) -> str:
    # The error code only (e.g. ResourceNotFoundException): never the item, which holds user text.
    if isinstance(error, ClientError):
        return error.response.get("Error", {}).get("Code", "ClientError")
    return type(error).__name__
