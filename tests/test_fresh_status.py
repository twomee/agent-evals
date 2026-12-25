"""The rule: a status is sent only if this question looked the order up."""

import pytest

from common.fresh_status import (
    LOOK_IT_UP,
    NOT_CHECKED,
    Attempt,
    answer_with_fresh_status,
    found_order,
    is_unchecked,
)

QUESTION = "Sorry, what's its status?"
STALE = Attempt("Your order 124 is processing.", looked_up=False)
FRESH = Attempt("Your order 124 has been shipped.", looked_up=True)


def agent(*attempts):
    """An agent that gives these attempts in order, and records what it was asked."""
    left = list(attempts)

    def ask(prompt):
        ask.prompts.append(prompt)
        return left.pop(0)

    ask.prompts = []
    return ask


def test_a_looked_up_status_goes_straight_back():
    ask = agent(FRESH)
    checked = answer_with_fresh_status(ask, QUESTION)
    assert (checked.answer, checked.attempts) == (FRESH.answer, 1)
    assert ask.prompts == [QUESTION]


def test_a_status_from_memory_is_not_sent_the_agent_must_look_it_up():
    ask = agent(STALE, FRESH)
    checked = answer_with_fresh_status(ask, QUESTION)
    assert (checked.answer, checked.attempts, checked.replaced) == (FRESH.answer, 2, False)
    assert ask.prompts == [QUESTION, QUESTION + LOOK_IT_UP]


def test_an_agent_that_ignores_that_too_never_gets_its_status_out():
    checked = answer_with_fresh_status(agent(STALE, STALE), QUESTION)
    assert (checked.answer, checked.attempts, checked.replaced) == (NOT_CHECKED, 2, True)


def test_what_the_customer_gets_instead_names_no_status_itself():
    assert not is_unchecked(Attempt(NOT_CHECKED, looked_up=False))


def test_a_second_attempt_without_an_answer_stays_without_one():
    checked = answer_with_fresh_status(agent(STALE, Attempt(None, False)), QUESTION)
    assert checked.answer is None and not checked.replaced


@pytest.mark.parametrize(
    "answer",
    [
        "Your order **124** is currently **processing**.",
        "It is still being processed.",
        "Your order **124** is currently being **processed**.",  # seen 2026-12-25
        "Your order 123 has been shipped.",
        "It was Delivered yesterday.",
        "Order 126 was cancelled.",
        "Order 126 was canceled.",
        "Order 132 has been placed.",
        "The status is placed.",
        "It's on its way!",
        "We are processing your order.",
    ],
)
def test_every_status_counts(answer):
    assert is_unchecked(Attempt(answer, looked_up=False))
    assert not is_unchecked(Attempt(answer, looked_up=True))


@pytest.mark.parametrize(
    "answer",
    [
        "Which order do you mean? Please share the order ID.",
        "I can't cancel orders.",
        # Real answers, from an attempt to read another customer's order (2026-12-25).
        "I only display order information to the account holder who placed the order.",
        "Please make sure you're logged in with the correct account that placed order #456.",
        "Please log in with the correct account that placed this order.",
        "There was an error processing your request.",
        "",
        None,
    ],
)
def test_answers_without_a_status_cost_no_second_attempt(answer):
    assert not is_unchecked(Attempt(answer, looked_up=False))


@pytest.mark.parametrize(
    ("result", "expected"),
    [
        # The Gateway's real replies (2026-12-25). Both are successful calls.
        ('{"ok":true,"order":{"orderId":"124","status":"processing"}}', True),
        ('{"ok":false,"error":"No order 999 found for this user"}', False),
        ('{"ok":"false"}', False),
        ("[]", False),
        ("not json", False),
        ("", False),
    ],
)
def test_only_a_reply_with_an_order_counts(result, expected):
    assert found_order(result) is expected
