"""The one-time setup of the CI test user, against moto's Cognito, Secrets Manager and DynamoDB."""

import json
from pathlib import Path

import boto3
import pytest
import setup_ci_user
from botocore.exceptions import ClientError
from cfn_yaml import load_template
from moto import mock_aws
from seed_eval_orders import ORDERS

ROOT = Path(__file__).resolve().parents[1]
REGION = setup_ci_user.REGION
USERNAME = "ci-eval@example.com"
PASSWORD = "Generated1Password2For3Tests"  # noqa: S105 - only ever inside moto


def app_pool():
    return load_template(ROOT / "template.yaml")["Resources"]["UserPool"]["Properties"]


def test_the_generated_password_meets_the_pools_rules():
    access = load_template(ROOT / "infra" / "github-access.template.yaml")
    generated = access["Resources"]["CiUserSecret"]["Properties"]["GenerateSecretString"]
    rules = app_pool()["Policies"]["PasswordPolicy"]
    assert generated["PasswordLength"] >= rules["MinimumLength"]
    # Upper, lower and digits are always there (Secrets Manager's default); symbols are left out.
    assert generated["ExcludePunctuation"] and not rules["RequireSymbols"]


@pytest.fixture
def aws(monkeypatch):
    for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN"):
        monkeypatch.setenv(name, "testing")
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    with mock_aws():
        cognito = boto3.client("cognito-idp", region_name=REGION)
        pool = cognito.create_user_pool(
            PoolName="users",
            UsernameAttributes=["email"],
            Policies=app_pool()["Policies"],  # the real rules the password must meet
        )
        pool_id = pool["UserPool"]["Id"]
        client = cognito.create_user_pool_client(
            UserPoolId=pool_id,
            ClientName="web",
            ExplicitAuthFlows=["ALLOW_USER_PASSWORD_AUTH", "ALLOW_REFRESH_TOKEN_AUTH"],
        )
        table = boto3.resource("dynamodb", region_name=REGION).create_table(
            TableName="orders",
            BillingMode="PAY_PER_REQUEST",
            KeySchema=[
                {"AttributeName": "userId", "KeyType": "HASH"},
                {"AttributeName": "orderId", "KeyType": "RANGE"},
            ],
            AttributeDefinitions=[
                {"AttributeName": "userId", "AttributeType": "S"},
                {"AttributeName": "orderId", "AttributeType": "S"},
            ],
        )
        yield {
            "cognito": cognito,
            "pool_id": pool_id,
            "client_id": client["UserPoolClient"]["ClientId"],
            "table": table,
        }


def run(aws, password=PASSWORD):
    return setup_ci_user.set_up(
        aws["cognito"],
        aws["table"],
        aws["pool_id"],
        aws["client_id"],
        setup_ci_user.Login(USERNAME, password),
    )


def orders_of(aws, user_id):
    items = aws["table"].scan()["Items"]
    return sorted(
        ({k: v for k, v in i.items() if k != "userId"} for i in items if i["userId"] == user_id),
        key=lambda o: o["orderId"],
    )


def test_creates_a_user_who_can_sign_in_and_owns_the_eval_orders(aws):
    user_id = run(aws)
    user = aws["cognito"].admin_get_user(UserPoolId=aws["pool_id"], Username=USERNAME)
    # CONFIRMED, not FORCE_CHANGE_PASSWORD: a job can't answer "choose a new password".
    assert user["UserStatus"] == "CONFIRMED"
    # The orders' key is the sub, the same id the Gateway's interceptor puts in every tool call.
    assert {"Name": "sub", "Value": user_id} in user["UserAttributes"]
    assert orders_of(aws, user_id) == ORDERS


def test_running_again_keeps_the_user_and_takes_the_new_password(aws):
    first = run(aws)
    assert run(aws, "Another1Password2After3Rotation") == first
    with pytest.raises(ClientError):
        setup_ci_user.sign_in(
            aws["cognito"], aws["client_id"], setup_ci_user.Login(USERNAME, PASSWORD)
        )


def test_running_again_puts_changed_orders_back_and_leaves_other_customers_alone(aws):
    user_id = run(aws)
    aws["table"].put_item(Item={"userId": user_id, "orderId": "123", "status": "lost"})
    other = {"userId": "a-real-customer", "orderId": "123", "item": "lamp", "status": "placed"}
    aws["table"].put_item(Item=other)
    run(aws)
    assert orders_of(aws, user_id) == ORDERS
    assert aws["table"].get_item(Key={"userId": other["userId"], "orderId": "123"})["Item"] == other


def test_a_sign_in_that_wants_another_step_is_a_failure():
    class AsksForMore:
        def initiate_auth(self, **_):
            return {"ChallengeName": "NEW_PASSWORD_REQUIRED"}

    with pytest.raises(RuntimeError, match="NEW_PASSWORD_REQUIRED"):
        setup_ci_user.sign_in(AsksForMore(), "client", setup_ci_user.Login(USERNAME, PASSWORD))


def test_the_password_never_shows_when_the_login_is_printed():
    assert PASSWORD not in repr(setup_ci_user.Login(USERNAME, PASSWORD))


def test_main_reads_everything_from_the_two_stacks_and_prints_no_password(aws, monkeypatch, capsys):
    secret = boto3.client("secretsmanager", region_name=REGION).create_secret(
        Name="ci-user",
        SecretString=json.dumps({"username": USERNAME, "password": PASSWORD}),
    )
    outputs = {
        setup_ci_user.APP_STACK: {
            "UserPoolId": aws["pool_id"],
            "UserPoolClientId": aws["client_id"],
            "OrdersTableName": "orders",
        },
        setup_ci_user.ACCESS_STACK: {"CiUserSecretArn": secret["ARN"]},
    }
    monkeypatch.setattr(setup_ci_user, "stack_outputs", lambda _, stack: outputs[stack])
    assert setup_ci_user.main() == 0
    printed = capsys.readouterr()
    assert "can sign in" in printed.out
    assert PASSWORD not in printed.out + printed.err


def test_a_stack_deployed_before_this_change_gets_a_clear_message(aws, monkeypatch, capsys):
    monkeypatch.setattr(setup_ci_user, "stack_outputs", lambda *_: {})
    assert setup_ci_user.main() == 2
    assert "CiUserSecretArn" in capsys.readouterr().err
