"""The get_order tool: business rules, independent of Lambda and of DynamoDB."""

import re
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Protocol

# Order IDs are ours, so they have a known shape. Anything else is the model guessing or
# being steered by the user, and is rejected before it reaches the database.
ORDER_ID_PATTERN = re.compile(r"^[A-Za-z0-9-]{1,64}$")

# Fields the agent may see. Internal attributes added to the table later stay private by default.
PUBLIC_FIELDS = ("orderId", "status", "item", "createdAt")


class MissingIdentityError(RuntimeError):
    """The tool was called without a verified user ID: a wiring bug, never the user's fault."""


class Repository(Protocol):
    def get(self, user_id: str, order_id: str) -> dict[str, Any] | None: ...


@dataclass(frozen=True)
class ToolResult:
    ok: bool
    order: dict[str, Any] | None = None
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        if self.ok:
            return {"ok": True, "order": self.order}
        return {"ok": False, "error": self.error}


def get_order(repository: Repository, user_id: Any, order_id: Any) -> ToolResult:
    # Fail closed: without an identity there is nothing safe to do. This raises instead of
    # returning an error to the model, because it means Gateway/interceptor wiring is broken.
    if not isinstance(user_id, str) or not user_id.strip():
        raise MissingIdentityError("get_order called without a verified userId")

    if not isinstance(order_id, str) or not ORDER_ID_PATTERN.fullmatch(order_id):
        return ToolResult(ok=False, error="orderId must be 1-64 letters, digits or dashes")

    item = repository.get(user_id, order_id)
    if item is None:
        # Same answer for "doesn't exist" and "belongs to someone else": the tool must not
        # confirm that another user's order exists.
        return ToolResult(ok=False, error=f"No order {order_id} found for this user")

    return ToolResult(ok=True, order={k: _plain(item[k]) for k in PUBLIC_FIELDS if k in item})


def _plain(value: Any) -> Any:
    # boto3 returns numbers as Decimal, which json.dumps cannot serialize
    if isinstance(value, Decimal):
        return int(value) if value == int(value) else float(value)
    return value
