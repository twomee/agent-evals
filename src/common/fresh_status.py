"""The rule: an answer that names an order status is sent only if THIS question looked it up.

With memory, the previous answer ("order 124 is processing") is right there in the messages, and
the model repeats it: 9 of 10 runs on 2026-12-25. If the order changed since, the customer gets a
wrong answer that sounds certain. A prompt makes that rarer. This check doesn't depend on the
model choosing well:

    answer --> names a status, and no successful lookup? --no--> send it
                       | yes
                       v
           ask once more, told to look the order up --> same check --ok--> send it
                                                             | not ok
                                                             v
                                                     send NOT_CHECKED instead

Independent of the loop, so every agent gets the same rule.

What it can't see: that the lookup was for another order than the one in the answer. And it works
on words, so an unusual wording of a status can pass, and a harmless answer can cost one more try.
"""

import json
import re
from collections.abc import Callable
from dataclasses import dataclass

LOOKUP_TOOL = "get_order"  # the Gateway names it <target>___get_order

STATUS = re.compile(
    r"\b(?:"
    r"processing(?! (?:your|the|this) request)"  # "an error processing your request" is no status
    r"|being processed|shipped|delivered|cancell?ed|on its way"
    r"|placed(?! (?:order|(?:the|this|that|your|an?) order|it\b))"  # "who placed the order"
    r")\b",
    re.IGNORECASE,
)

LOOK_IT_UP = (
    "\n\n(Look the order up with the get_order tool before you answer. An order's status can "
    "change at any moment, so a status from earlier in this conversation may be wrong.)"
)
NOT_CHECKED = (
    "Sorry, I couldn't check the current status of your order. "
    "Please ask again and include the order number."
)


@dataclass(frozen=True)
class Attempt:
    answer: str | None  # None: the agent stopped without an answer
    looked_up: bool  # a lookup FOUND an order while answering this question


@dataclass(frozen=True)
class Checked:
    answer: str | None
    attempts: int
    replaced: bool  # both attempts named an unchecked status: the customer gets NOT_CHECKED


def is_lookup(tool_name: str) -> bool:
    return tool_name == LOOKUP_TOOL or tool_name.endswith(f"___{LOOKUP_TOOL}")


def found_order(result: str) -> bool:
    """Did get_order return an order? "No order found" is a successful call too, with ok: false.

    Anything we can't read counts as no: better one more try than a status nobody checked.
    """
    try:
        reply = json.loads(result)
    except ValueError:
        return False
    return isinstance(reply, dict) and reply.get("ok") is True


def is_unchecked(attempt: Attempt) -> bool:
    text = (attempt.answer or "").replace("*", "")  # the model writes "being **processed**"
    return bool(STATUS.search(text)) and not attempt.looked_up


def answer_with_fresh_status(ask: Callable[[str], Attempt], question: str) -> Checked:
    """ask runs the agent on a prompt. Both attempts must start from the same history: the first
    answer is never shown to the second attempt, or it would be one more status to repeat."""
    first = ask(question)
    if not is_unchecked(first):
        return Checked(first.answer, attempts=1, replaced=False)
    second = ask(question + LOOK_IT_UP)
    if not is_unchecked(second):
        return Checked(second.answer, attempts=2, replaced=False)
    return Checked(NOT_CHECKED, attempts=2, replaced=True)
