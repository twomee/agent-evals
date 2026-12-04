import logging

import pytest

import interceptors.handler as handler
from common.config import MissingSettingError
from interceptors.token_verifier import InvalidTokenError


class FakeVerifier:
    """Accepts exactly one token and says it belongs to abc-111."""

    def verify(self, authorization):
        if authorization != "Bearer good":
            raise InvalidTokenError("token rejected: test")
        return "abc-111"


@pytest.fixture(autouse=True)
def fake_verifier(monkeypatch):
    monkeypatch.setattr(handler, "_verifier", FakeVerifier())


def event(body, headers=None):
    return {
        "interceptorInputVersion": "1.0",
        "mcp": {
            "gatewayRequest": {
                "path": "/mcp",
                "httpMethod": "POST",
                "headers": headers,
                "body": body,
            }
        },
    }


def tool_call(arguments):
    return {
        "jsonrpc": "2.0",
        "id": 7,
        "method": "tools/call",
        "params": {"name": "orders___get_order", "arguments": arguments},
    }


def test_the_attack_is_rewritten_to_the_callers_own_id(caplog):
    caplog.set_level(logging.WARNING)
    out = handler.lambda_handler(
        event(
            tool_call({"orderId": "123", "userId": "someone-else"}),
            {"Authorization": "Bearer good"},
        ),
        None,
    )

    assert out["interceptorOutputVersion"] == "1.0"
    sent = out["mcp"]["transformedGatewayRequest"]["body"]["params"]["arguments"]
    assert sent == {"orderId": "123", "userId": "abc-111"}
    assert "differed from the token" in caplog.text
    assert "someone-else" not in caplog.text  # never log the IDs


def test_header_name_case_does_not_matter():
    out = handler.lambda_handler(
        event(tool_call({"orderId": "123"}), {"authorization": "Bearer good"}), None
    )

    assert (
        out["mcp"]["transformedGatewayRequest"]["body"]["params"]["arguments"]["userId"]
        == "abc-111"
    )


def test_tools_list_passes_through():
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}

    out = handler.lambda_handler(event(body, {"Authorization": "Bearer good"}), None)

    assert out["mcp"]["transformedGatewayRequest"]["body"] == body


@pytest.mark.parametrize("headers", [None, {}, {"Authorization": "Bearer forged"}])
def test_no_valid_token_is_answered_at_the_door(headers):
    out = handler.lambda_handler(event(tool_call({"orderId": "123"}), headers), None)

    response = out["mcp"]["transformedGatewayResponse"]
    assert "transformedGatewayRequest" not in out["mcp"]  # the tool never runs
    assert response["statusCode"] == 403
    assert response["body"]["id"] == 7
    assert response["body"]["error"]["message"] == "Forbidden"  # no reason leaks to the caller


@pytest.mark.parametrize(
    "bad_event", [{}, {"mcp": None}, {"mcp": {"gatewayRequest": {"body": "not json"}}}]
)
def test_a_malformed_event_fails_closed(bad_event):
    out = handler.lambda_handler(bad_event, None)

    assert "transformedGatewayResponse" in out["mcp"]


def test_missing_settings_fail_loudly(monkeypatch):
    monkeypatch.setattr(handler, "_verifier", None)
    monkeypatch.delenv("COGNITO_ISSUER", raising=False)
    monkeypatch.delenv("APP_CLIENT_ID", raising=False)

    with pytest.raises(MissingSettingError):
        handler._get_verifier()


def test_settings_build_the_verifier_once(monkeypatch):
    monkeypatch.setattr(handler, "_verifier", None)
    monkeypatch.setenv(
        "COGNITO_ISSUER", "https://cognito-idp.eu-central-1.amazonaws.com/eu-central-1_TEST"
    )
    monkeypatch.setenv("APP_CLIENT_ID", "client")

    assert handler._get_verifier() is handler._get_verifier()
