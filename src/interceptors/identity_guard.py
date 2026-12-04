"""The guard's rules: who may pass, and whose data a tool call may reach (ADR 0002).

Pure logic: no AWS, no network, no token parsing. The caller passes in the `sub` it has
already verified (or None), so every rule here can be tested with plain dictionaries.
"""

import copy
from dataclasses import dataclass
from typing import Any

# The argument every tool receives as "whose data". Whatever the caller wrote there is replaced.
USER_ID_ARGUMENT = "userId"


@dataclass(frozen=True)
class Allow:
    """Let the request through, as this (possibly changed) MCP body."""

    body: dict[str, Any]


@dataclass(frozen=True)
class Deny:
    """Stop the request at the door. The reason is for our logs, never for the caller."""

    reason: str


def guard(body: dict[str, Any], verified_sub: str | None) -> Allow | Deny:
    # Rule 1 - no valid ID card: stop. Fail closed, whatever the method.
    if not verified_sub:
        return Deny("no verified identity")

    # Rule 2 - anything that is not a tool call (tools/list, initialize, ...) carries no
    # "whose data" field, so there is nothing to fix: let it through unchanged.
    if body.get("method") != "tools/call":
        return Allow(body)

    # Rule 3 - a tool call: cross out the userId the caller wrote, copy in the verified one.
    # Every tool gets this, so a new tool can't forget it.
    params = body.get("params")
    if not isinstance(params, dict):
        return Deny("tools/call without params")
    arguments = params.get("arguments") or {}
    if not isinstance(arguments, dict):
        return Deny("tools/call arguments are not an object")

    changed = copy.deepcopy(body)  # never edit the caller's object in place
    changed["params"]["arguments"] = {**arguments, USER_ID_ARGUMENT: verified_sub}
    return Allow(changed)
