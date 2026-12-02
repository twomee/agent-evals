"""Guardrails on template.yaml for mistakes AWS accepts silently."""

from pathlib import Path

import pytest
import yaml

TEMPLATE_PATH = Path(__file__).resolve().parent.parent / "template.yaml"


class CloudFormationLoader(yaml.SafeLoader):
    """SafeLoader that tolerates CloudFormation short-form tags like !Ref and !GetAtt."""


def _construct_cfn_tag(loader, tag_suffix, node):
    if isinstance(node, yaml.ScalarNode):
        return {tag_suffix: loader.construct_scalar(node)}
    if isinstance(node, yaml.SequenceNode):
        return {tag_suffix: loader.construct_sequence(node)}
    return {tag_suffix: loader.construct_mapping(node)}


CloudFormationLoader.add_multi_constructor("!", _construct_cfn_tag)


@pytest.fixture(scope="module")
def template():
    return yaml.load(TEMPLATE_PATH.read_text(), Loader=CloudFormationLoader)  # noqa: S506 - SafeLoader subclass


def _of_type(template, resource_type):
    return {name: r for name, r in template["Resources"].items() if r["Type"] == resource_type}


def _flows(client_props):
    flows = client_props["ExplicitAuthFlows"]
    if "If" in flows:  # !If [condition, when_true, when_false]
        _, when_true, when_false = flows["If"]
        return {"true": set(when_true), "false": set(when_false)}
    return {"always": set(flows)}


# ---------------------------------------------------------------- ADR 0002: `sub` is the user ID
def test_user_pools_survive_stack_deletion_and_replacement(template):
    # A new pool means new `sub` values: every order keyed by an old one would be orphaned.
    pools = _of_type(template, "AWS::Cognito::UserPool")
    assert pools, "expected a user pool"
    for name, pool in pools.items():
        assert pool.get("DeletionPolicy") == "Retain", name
        assert pool.get("UpdateReplacePolicy") == "Retain", name


def test_no_public_sign_up(template):
    for name, pool in _of_type(template, "AWS::Cognito::UserPool").items():
        assert pool["Properties"]["AdminCreateUserConfig"]["AllowAdminCreateUserOnly"] is True, name


# ---------------------------------------------------------------- app clients
def test_browser_clients_have_no_secret_and_hide_which_users_exist(template):
    for name, client in _of_type(template, "AWS::Cognito::UserPoolClient").items():
        props = client["Properties"]
        assert props["GenerateSecret"] is False, name
        assert props["PreventUserExistenceErrors"] == "ENABLED", name


def test_password_sign_in_is_off_unless_explicitly_allowed(template):
    # USER_PASSWORD_AUTH sends the password itself to Cognito. Fine for a CLI test user in dev,
    # but the default (and prod) must be SRP only.
    param = template["Parameters"]["AllowPasswordSignInFromCli"]
    assert param["Default"] == "false"
    for name, client in _of_type(template, "AWS::Cognito::UserPoolClient").items():
        flows = _flows(client["Properties"])
        assert "ALLOW_USER_PASSWORD_AUTH" not in flows.get("false", set()), name
        assert "ALLOW_USER_PASSWORD_AUTH" not in flows.get("always", set()), name
        for allowed in flows.values():
            assert "ALLOW_USER_SRP_AUTH" in allowed, name


def _actions(function_props):
    actions = set()
    for policy in function_props.get("Policies", []):
        for statement in policy.get("Statement", []):
            action = statement["Action"]
            actions |= set(action if isinstance(action, list) else [action])
    return actions


# ---------------------------------------------------------------- the get_order tool
def test_orders_are_partitioned_by_owner(template):
    # ADR 0002: userId first, so no read can leave the caller's own partition.
    keys = template["Resources"]["OrdersTable"]["Properties"]["KeySchema"]
    assert keys == [
        {"AttributeName": "userId", "KeyType": "HASH"},
        {"AttributeName": "orderId", "KeyType": "RANGE"},
    ]


def test_get_order_can_only_read_one_item(template):
    props = template["Resources"]["GetOrderFunction"]["Properties"]
    assert _actions(props) == {"dynamodb:GetItem"}


def test_functions_are_not_invokable_by_other_accounts_or_services(template):
    # Who may call a tool is decided by IAM inside this account (later: the Gateway role).
    assert not _of_type(template, "AWS::Lambda::Permission")


def test_every_function_logs_to_a_log_group_with_retention(template):
    log_groups = _of_type(template, "AWS::Logs::LogGroup")
    for name, function in _of_type(template, "AWS::Serverless::Function").items():
        group = function["Properties"]["LoggingConfig"]["LogGroup"]["Ref"]
        assert log_groups[group]["Properties"]["RetentionInDays"] <= 30, name


def test_tokens_are_short_lived(template):
    for name, client in _of_type(template, "AWS::Cognito::UserPoolClient").items():
        props = client["Properties"]
        assert props["TokenValidityUnits"]["AccessToken"] == "minutes", name
        assert props["AccessTokenValidity"] <= 60, name
        assert props["IdTokenValidity"] <= 60, name
