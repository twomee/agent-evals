"""Lambda entry point for the get_order tool, called by AgentCore Gateway.

Gateway passes the tool arguments as the event. `orderId` is written by the model; `userId` is
written by the Gateway request interceptor from the verified JWT `sub`, overwriting anything the
model sent (ADR 0002). Only the Gateway role should hold lambda:InvokeFunction on this function.
"""

import logging
from typing import Any

import boto3

from common.config import require_env
from tools.get_order.get_order_tool import get_order
from tools.get_order.orders_repository import OrdersRepository

logger = logging.getLogger()
logger.setLevel(logging.INFO)

_repository: OrdersRepository | None = None


def _get_repository() -> OrdersRepository:
    global _repository
    if _repository is None:
        # Read settings before touching AWS, so a missing setting fails with its own name
        # instead of a confusing boto3 error (seen in CI, which has no AWS region set).
        table_name = require_env("ORDERS_TABLE")
        table = boto3.resource("dynamodb").Table(table_name)
        _repository = OrdersRepository(table)
    return _repository


def lambda_handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    result = get_order(_get_repository(), event.get("userId"), event.get("orderId"))
    # Log the outcome, not the order: tool results can hold personal data.
    logger.info("get_order ok=%s", result.ok)
    return result.to_dict()
