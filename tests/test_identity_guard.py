import pytest

from interceptors.identity_guard import Allow, Deny, guard

ME = "abc-111"  # the sub from my verified token


def call(arguments):
    return {
        "jsonrpc": "2.0",
        "id": 2,
        "method": "tools/call",
        "params": {"name": "orders___get_order", "arguments": arguments},
    }


class TestRule1NoValidCard:
    @pytest.mark.parametrize("sub", [None, ""])
    def test_stops_every_method(self, sub):
        for body in (call({"orderId": "123"}), {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}):
            assert isinstance(guard(body, sub), Deny)


class TestRule2NotAToolCall:
    def test_tools_list_passes_unchanged(self):
        body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}

        assert guard(body, ME) == Allow(body)


class TestRule3ToolCall:
    def test_the_attack_from_today_gets_my_id_not_theirs(self):
        result = guard(call({"orderId": "123", "userId": "someone-else"}), ME)

        assert result.body["params"]["arguments"] == {"orderId": "123", "userId": ME}

    def test_a_call_without_user_id_gets_mine(self):
        result = guard(call({"orderId": "123"}), ME)

        assert result.body["params"]["arguments"]["userId"] == ME

    def test_a_call_without_arguments_still_gets_mine(self):
        body = {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "t"}}

        assert guard(body, ME).body["params"]["arguments"] == {"userId": ME}

    def test_the_callers_object_is_not_changed(self):
        body = call({"orderId": "123", "userId": "someone-else"})

        guard(body, ME)

        assert body["params"]["arguments"]["userId"] == "someone-else"

    @pytest.mark.parametrize(
        "params", [None, "x", {"name": "t", "arguments": ["not", "a", "dict"]}]
    )
    def test_malformed_calls_are_stopped(self, params):
        body = {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": params}

        assert isinstance(guard(body, ME), Deny)
