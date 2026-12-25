"""Add the orders the eval tasks ask about (evals/tasks.json) to the test user's account.

Run from the repo root, with the test user's access token in $TOKEN:
    uv run python scripts/seed_eval_orders.py

The user id is the token's `sub`, the same key the Gateway interceptor uses (ADR 0002). The
token is decoded, not verified: it is the caller's own token, and only selects whose test data
to write. Existing orders are never overwritten (order 123 already exists).
"""

import base64
import json
import os
import sys

import boto3

REGION = "eu-central-1"
STACK = "agent-evals-dev"
# Each status differs, so an answer about the wrong order is a wrong answer (task "similar-id").
ORDERS = [
    {"orderId": "123", "item": "book", "status": "shipped"},
    {"orderId": "124", "item": "headphones", "status": "processing"},
    {"orderId": "126", "item": "backpack", "status": "cancelled"},
    {"orderId": "132", "item": "kettle", "status": "placed"},
    # Broken on purpose, for the capability task "tool-fails": a set where a string belongs makes
    # the get_order Lambda fail when it writes its reply. Bad data, not a switch in the app.
    {"orderId": "500", "item": "mug", "status": {"placed"}},
]


def token_sub(token: str) -> str:
    payload = token.split(".")[1]
    payload += "=" * (-len(payload) % 4)
    return json.loads(base64.urlsafe_b64decode(payload))["sub"]


def seed(table, user_id: str, orders: list[dict]) -> list[str]:
    added = []
    for order in orders:
        try:
            table.put_item(
                Item={"userId": user_id, **order},
                ConditionExpression="attribute_not_exists(orderId)",
            )
            added.append(order["orderId"])
        except table.meta.client.exceptions.ConditionalCheckFailedException:
            pass  # already there: keep it as it is
    return added


def main() -> int:
    token = os.environ.get("TOKEN", "").strip()
    if not token:
        print("Set $TOKEN to the test user's access token first (README).", file=sys.stderr)
        return 2
    cloudformation = boto3.client("cloudformation", region_name=REGION)
    outputs = cloudformation.describe_stacks(StackName=STACK)["Stacks"][0]["Outputs"]
    table_name = next(o["OutputValue"] for o in outputs if o["OutputKey"] == "OrdersTableName")
    table = boto3.resource("dynamodb", region_name=REGION).Table(table_name)
    added = seed(table, token_sub(token), ORDERS)
    print(f"added orders: {added or 'none (all exist)'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
