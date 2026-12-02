"""Data access for the Orders table. The only module that knows how orders are stored."""

from typing import Any, Protocol


class OrdersTable(Protocol):
    def get_item(self, *, Key: dict[str, str]) -> dict[str, Any]: ...  # noqa: N803 - boto3 name


class OrdersRepository:
    def __init__(self, table: OrdersTable) -> None:
        self._table = table

    def get(self, user_id: str, order_id: str) -> dict[str, Any] | None:
        # The key is userId (partition) + orderId (sort). There is no way to read an order
        # without naming its owner, so a caller holding user A's ID can never reach user B's.
        response = self._table.get_item(Key={"userId": user_id, "orderId": order_id})
        return response.get("Item")
