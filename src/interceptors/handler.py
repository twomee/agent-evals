"""Lambda entry point of the Gateway REQUEST interceptor: the guard at every tool's door.

Glue only: read the Gateway's event, verify the caller's token (common.token_verifier), apply the
rules (identity_guard), answer in the Gateway's format. Event and output shapes are from the
AgentCore "Gateway interceptors" docs (interceptorInputVersion / interceptorOutputVersion 1.0).
Gateway may retry an interceptor, so this must be idempotent: overwriting userId always is.
"""

import logging
from typing import Any

from common.config import require_env
from common.token_verifier import CognitoTokenVerifier, InvalidTokenError
from interceptors.identity_guard import USER_ID_ARGUMENT, Deny, guard

logger = logging.getLogger()
logger.setLevel(logging.INFO)

OUTPUT_VERSION = "1.0"
# JSON-RPC "server error" range. The caller learns only that it was refused, never why.
DENIED_CODE = -32001

_verifier: CognitoTokenVerifier | None = None


def _get_verifier() -> CognitoTokenVerifier:
    global _verifier
    if _verifier is None:  # built once per warm Lambda, so the key cache survives between calls
        _verifier = CognitoTokenVerifier(
            issuer=require_env("COGNITO_ISSUER"), client_id=require_env("APP_CLIENT_ID")
        )
    return _verifier


def lambda_handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    request = (event.get("mcp") or {}).get("gatewayRequest") or {}
    body = request.get("body")
    if not isinstance(body, dict):
        logger.warning("interceptor: no MCP body in the event")
        return _deny({}, "no MCP body")

    sub = _verified_sub(request.get("headers") or {})
    decision = guard(body, sub)
    if isinstance(decision, Deny):
        return _deny(body, decision.reason)

    _warn_on_impersonation(body, sub)
    logger.info("interceptor: allow method=%s", body.get("method"))
    return {
        "interceptorOutputVersion": OUTPUT_VERSION,
        "mcp": {"transformedGatewayRequest": {"body": decision.body}},
    }


def _verified_sub(headers: dict[str, Any]) -> str | None:
    # HTTP header names are case-insensitive, so don't depend on how the Gateway spells it.
    authorization = next((v for k, v in headers.items() if k.lower() == "authorization"), None)
    try:
        return _get_verifier().verify(authorization)
    except InvalidTokenError as error:
        logger.warning("interceptor: %s", error)
        return None


def _warn_on_impersonation(body: dict[str, Any], sub: str | None) -> None:
    # The guard overwrites it either way. A different value means someone tried to read
    # another user's data: worth an alarm. Log that it happened, never the IDs themselves.
    arguments = (body.get("params") or {}).get("arguments") or {}
    sent = arguments.get(USER_ID_ARGUMENT) if isinstance(arguments, dict) else None
    if sent is not None and sent != sub:
        logger.warning("interceptor: caller-supplied userId differed from the token; overwritten")


def _deny(body: dict[str, Any], reason: str) -> dict[str, Any]:
    logger.warning("interceptor: deny (%s)", reason)
    # A transformedGatewayResponse makes the Gateway answer at once: the tool never runs.
    return {
        "interceptorOutputVersion": OUTPUT_VERSION,
        "mcp": {
            "transformedGatewayResponse": {
                "statusCode": 403,
                "body": {
                    "jsonrpc": "2.0",
                    "id": body.get("id"),
                    "error": {"code": DENIED_CODE, "message": "Forbidden"},
                },
            }
        },
    }
