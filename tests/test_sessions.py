"""The DynamoDB session store, against moto's in-memory DynamoDB (real key conditions)."""

import boto3
import pytest
from moto import mock_aws

from scratch_agent.sessions import (
    DynamoSessionStore,
    InvalidSessionError,
    SessionStoreError,
)

TABLE = "sessions"
DAY = 24 * 60 * 60
START = 1_800_000_000  # seconds since the epoch: any fixed moment


class Clock:
    """time.time_ns that moves forward one second per call, so every save gets its own key."""

    def __init__(self, seconds=START):
        self.ns = seconds * 1_000_000_000

    def __call__(self):
        self.ns += 1_000_000_000
        return self.ns


@pytest.fixture
def table():
    with mock_aws():
        dynamodb = boto3.resource("dynamodb", region_name="eu-central-1")
        yield dynamodb.create_table(
            TableName=TABLE,
            KeySchema=[
                {"AttributeName": "PK", "KeyType": "HASH"},
                {"AttributeName": "SK", "KeyType": "RANGE"},
            ],
            AttributeDefinitions=[
                {"AttributeName": "PK", "AttributeType": "S"},
                {"AttributeName": "SK", "AttributeType": "S"},
            ],
            BillingMode="PAY_PER_REQUEST",
        )


@pytest.fixture
def store(table):
    return DynamoSessionStore(table, now_ns=Clock())


def turn(question, answer):
    return [{"role": "user", "content": question}, {"role": "assistant", "content": answer}]


# ---------------------------------------------------------------- load and save
def test_a_new_session_is_empty(store):
    assert store.load("alice", "s1") == []


def test_turns_come_back_in_order_as_messages(store):
    store.save_turn("alice", "s1", "Where is order 42?", "It shipped.")
    store.save_turn("alice", "s1", "When was that?", "Yesterday.")

    assert store.load("alice", "s1") == [
        *turn("Where is order 42?", "It shipped."),
        *turn("When was that?", "Yesterday."),
    ]


def test_question_and_answer_are_one_item(store, table):
    # One write per turn: history can never end with a question that has no answer.
    store.save_turn("alice", "s1", "q", "a")
    assert table.scan()["Count"] == 1


# ---------------------------------------------------------------- ownership (IDOR)
def test_another_user_with_the_same_session_id_sees_nothing(store):
    store.save_turn("alice", "s1", "my address is ...", "noted")
    assert store.load("mallory", "s1") == []


def test_sessions_of_one_user_stay_apart(store):
    store.save_turn("alice", "s1", "q1", "a1")
    store.save_turn("alice", "s2", "q2", "a2")
    assert store.load("alice", "s1") == turn("q1", "a1")


def test_the_key_is_built_from_the_user_not_from_the_session(store, table):
    store.save_turn("alice", "s1", "q", "a")
    item = table.scan()["Items"][0]
    assert item["PK"] == "USER#alice"
    assert item["SK"].startswith("SESSION#s1#")


@pytest.mark.parametrize("session_id", ["", "a#b", "a b", "x" * 129, "../s1"])
def test_a_session_id_that_could_reach_another_key_is_refused(store, session_id):
    # "a#b" would share the prefix SESSION#a# with session "a": refuse it, never escape it.
    with pytest.raises(InvalidSessionError):
        store.load("alice", session_id)
    with pytest.raises(InvalidSessionError):
        store.save_turn("alice", session_id, "q", "a")


def test_an_empty_user_is_refused(store):
    with pytest.raises(InvalidSessionError):
        store.load("", "s1")


# ---------------------------------------------------------------- limits
def test_only_the_most_recent_turns_are_sent(table):
    store = DynamoSessionStore(table, max_turns=3, now_ns=Clock())
    for n in range(1, 6):
        store.save_turn("alice", "s1", f"q{n}", f"a{n}")

    assert store.load("alice", "s1") == [*turn("q3", "a3"), *turn("q4", "a4"), *turn("q5", "a5")]


def test_each_turn_expires_after_the_ttl(table):
    clock = Clock()
    DynamoSessionStore(table, ttl_days=7, now_ns=clock).save_turn("alice", "s1", "q", "a")
    item = table.scan()["Items"][0]
    assert int(item["expires_at"]) == clock.ns // 1_000_000_000 + 7 * DAY


def test_an_expired_turn_is_not_sent_even_before_dynamodb_deletes_it(table):
    # DynamoDB TTL deletes lazily (often within a day or two), so the read filters too.
    clock = Clock()
    store = DynamoSessionStore(table, ttl_days=1, now_ns=clock)
    store.save_turn("alice", "s1", "old", "old answer")
    clock.ns += 2 * DAY * 1_000_000_000
    store.save_turn("alice", "s1", "new", "new answer")

    assert store.load("alice", "s1") == turn("new", "new answer")


# ---------------------------------------------------------------- failures
def test_a_turn_is_never_overwritten(table):
    frozen = DynamoSessionStore(table, now_ns=lambda: START * 1_000_000_000)
    frozen.save_turn("alice", "s1", "first", "a")
    with pytest.raises(SessionStoreError):
        frozen.save_turn("alice", "s1", "second", "b")
    assert frozen.load("alice", "s1") == turn("first", "a")


def test_dynamodb_errors_become_one_error_type(table):
    with mock_aws():
        missing = boto3.resource("dynamodb", region_name="eu-central-1").Table("no-such-table")
        store = DynamoSessionStore(missing, now_ns=Clock())
        with pytest.raises(SessionStoreError):
            store.load("alice", "s1")
        with pytest.raises(SessionStoreError):
            store.save_turn("alice", "s1", "q", "a")
