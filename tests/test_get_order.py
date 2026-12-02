from decimal import Decimal

import pytest

from tools.get_order import handler
from tools.get_order.get_order_tool import MissingIdentityError, get_order
from tools.get_order.orders_repository import OrdersRepository

USER_A = "93e4a802-60b1-7085-9276-c679bb3853ca"
USER_B = "11111111-2222-3333-4444-555555555555"


class FakeOrdersTable:
    """In-memory table with the real key: userId + orderId."""

    def __init__(self, items):
        self.items = {(i["userId"], i["orderId"]): i for i in items}
        self.reads = []

    def get_item(self, *, Key):  # noqa: N803 - mirrors boto3
        assert set(Key) == {"userId", "orderId"}, "every read must name the owner"
        self.reads.append(Key)
        item = self.items.get((Key["userId"], Key["orderId"]))
        return {"Item": item} if item else {}


@pytest.fixture
def table():
    return FakeOrdersTable(
        [
            {
                "userId": USER_A,
                "orderId": "123",
                "status": "shipped",
                "item": "book",
                "createdAt": "2026-12-01",
                "quantity": Decimal("2"),
                "internalNotes": "VIP customer",
            },
            {"userId": USER_B, "orderId": "456", "status": "placed", "item": "lamp"},
        ]
    )


@pytest.fixture
def repo(table):
    return OrdersRepository(table)


class TestGetOrder:
    def test_returns_the_users_own_order(self, repo):
        result = get_order(repo, USER_A, "123")

        assert result.ok
        assert result.order == {
            "orderId": "123",
            "status": "shipped",
            "item": "book",
            "createdAt": "2026-12-01",
        }

    def test_internal_fields_never_reach_the_agent(self, repo):
        assert "internalNotes" not in get_order(repo, USER_A, "123").order

    def test_another_users_order_looks_exactly_like_a_missing_one(self, repo):
        # User A asks for B's order 456. The read happens inside A's partition, finds nothing,
        # and the answer must not reveal that order 456 exists.
        someone_elses = get_order(repo, USER_A, "456")
        nonexistent = get_order(repo, USER_A, "999")

        assert not someone_elses.ok
        assert someone_elses.error.replace("456", "X") == nonexistent.error.replace("999", "X")

    @pytest.mark.parametrize("user_id", [None, "", "   ", 42])
    def test_no_verified_identity_fails_closed(self, repo, table, user_id):
        with pytest.raises(MissingIdentityError):
            get_order(repo, user_id, "123")
        assert table.reads == []

    @pytest.mark.parametrize(
        "order_id", [None, "", 123, "a" * 65, "123; DROP", "../456", "123\n456"]
    )
    def test_malformed_order_id_is_rejected_before_any_read(self, repo, table, order_id):
        result = get_order(repo, USER_A, order_id)

        assert not result.ok
        assert table.reads == []


class TestHandler:
    def test_reads_tool_arguments_from_the_event(self, monkeypatch, repo):
        monkeypatch.setattr(handler, "_get_repository", lambda: repo)

        response = handler.lambda_handler({"orderId": "123", "userId": USER_A}, None)

        assert response == {"ok": True, "order": get_order(repo, USER_A, "123").order}

    def test_error_result_is_returned_to_the_agent_not_raised(self, monkeypatch, repo):
        monkeypatch.setattr(handler, "_get_repository", lambda: repo)

        response = handler.lambda_handler({"orderId": "999", "userId": USER_A}, None)

        assert response == {"ok": False, "error": "No order 999 found for this user"}

    def test_missing_table_setting_fails_loudly(self, monkeypatch):
        monkeypatch.setattr(handler, "_repository", None)
        monkeypatch.delenv("ORDERS_TABLE", raising=False)

        with pytest.raises(RuntimeError, match="ORDERS_TABLE"):
            handler.lambda_handler({"orderId": "123", "userId": USER_A}, None)
