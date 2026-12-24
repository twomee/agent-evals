"""Guardrails on who GitHub Actions may be in AWS (infra/github-access.template.yaml)."""

import re
from fnmatch import fnmatchcase
from pathlib import Path

import pytest
from cfn_yaml import load_template

ROOT = Path(__file__).resolve().parents[1]
ISSUER = "token.actions.githubusercontent.com"
READ_ONLY = re.compile(r"^[a-z0-9-]+:(Get|List|Describe|Filter)[A-Za-z]+$")


@pytest.fixture(scope="module")
def access():
    return load_template(ROOT / "infra" / "github-access.template.yaml")


def roles(template):
    return {n: r["Properties"] for n, r in template["Resources"].items() if "Role" in r["Type"]}


def as_list(value):
    return value if isinstance(value, list) else [value]


def statements(role):
    return [s for p in role["Policies"] for s in p["PolicyDocument"]["Statement"]]


def allowed_actions(role):
    return {a for s in statements(role) if s["Effect"] == "Allow" for a in as_list(s["Action"])}


@pytest.fixture(scope="module")
def app():
    return load_template(ROOT / "template.yaml")


GITHUB = {
    "Principal": {"Federated": {"Ref": "GitHubProvider"}},
    "Action": "sts:AssumeRoleWithWebIdentity",
}
# Exactly these, exactly equal. StringLike, or no sub, would let in other branches, pull
# requests, or any repo on GitHub.
TRUST = {
    "EvalRole": GITHUB
    | {
        "Condition": {
            "StringEquals": {
                f"{ISSUER}:aud": "sts.amazonaws.com",
                f"{ISSUER}:sub": {"Sub": "${RepoSubject}:ref:refs/heads/main"},
            }
        }
    },
    # A different sub than the eval role's, or the read-only eval job could deploy.
    "DeployRole": GITHUB
    | {
        "Condition": {
            "StringEquals": {
                f"{ISSUER}:aud": "sts.amazonaws.com",
                f"{ISSUER}:sub": {"Sub": "${RepoSubject}:environment:${GitHubEnvironment}"},
                f"{ISSUER}:ref": "refs/heads/main",
            }
        }
    },
    "ExecutionRole": {
        "Principal": {"Service": "cloudformation.amazonaws.com"},
        "Action": "sts:AssumeRole",
    },
}


def test_each_role_can_be_taken_only_by_the_one_it_is_for(access):
    trust = {n: r["AssumeRolePolicyDocument"]["Statement"] for n, r in roles(access).items()}
    assert trust == {name: [{"Effect": "Allow"} | who] for name, who in TRUST.items()}


def test_the_repo_is_matched_by_its_permanent_ids_without_wildcards(access):
    parameter = access["Parameters"]["RepoSubject"]
    pattern = re.compile(parameter["AllowedPattern"])
    assert pattern.match(parameter["Default"])
    for loose in ("repo:twomee/agent-evals", "repo:twomee@1/*", "repo:*", "repo:a@1/b@2:*"):
        assert not pattern.match(loose), loose


def test_the_eval_role_only_reads_and_only_named_resources(access):
    role = roles(access)["EvalRole"]
    assert "ManagedPolicyArns" not in role
    for policy in role["Policies"]:
        for statement in policy["PolicyDocument"]["Statement"]:
            actions = statement["Action"]
            for action in [actions] if isinstance(actions, str) else actions:
                assert READ_ONLY.match(action), action
            assert statement["Resource"]["Sub"].startswith("arn:"), statement["Sid"]


def test_ci_deploys_a_stack_that_cannot_change_who_ci_is():
    # The app stack is what a merge changes. Trust in GitHub must never move into it.
    assert ISSUER not in (ROOT / "template.yaml").read_text()
    assert "OIDCProvider" not in (ROOT / "template.yaml").read_text()


def test_no_wildcard_actions_and_no_managed_policies(access):
    for name, role in roles(access).items():
        assert "ManagedPolicyArns" not in role, name
        assert not [a for a in allowed_actions(role) if "*" in a], name


def test_the_deploy_role_only_uploads_code_and_starts_a_deploy(access):
    role = roles(access)["DeployRole"]
    assert {a for a in allowed_actions(role) if not a.startswith("cloudformation:")} == {
        "s3:PutObject",
        "s3:GetObject",
        "s3:ListBucket",
        "iam:PassRole",
    }
    # These act without a change set, so the execution-role condition would not cover them.
    assert not allowed_actions(role) & {
        "cloudformation:CreateStack",
        "cloudformation:UpdateStack",
        "cloudformation:DeleteStack",
        "cloudformation:SetStackPolicy",
    }


def test_a_deploy_always_runs_as_the_execution_role(access):
    by_sid = {s["Sid"]: s for s in statements(roles(access)["DeployRole"])}
    assert by_sid["PlanAChangeOnlyAsTheExecutionRole"]["Condition"] == {
        "StringEquals": {"cloudformation:RoleArn": {"GetAtt": "ExecutionRole.Arn"}}
    }
    assert by_sid["HandCloudFormationItsRole"]["Resource"] == {"GetAtt": "ExecutionRole.Arn"}
    creates = [
        s for s in by_sid.values() if "cloudformation:CreateChangeSet" in as_list(s["Action"])
    ]
    # The only other one is AWS's own SAM transform, which is not a stack.
    assert {s["Sid"] for s in creates} == {
        "PlanAChangeOnlyAsTheExecutionRole",
        "ExpandTheSamTemplate",
    }


def test_permissions_are_given_only_under_the_boundary(access):
    gives = {"iam:CreateRole", "iam:PutRolePolicy", "iam:AttachRolePolicy"}
    found = set()
    for statement in statements(roles(access)["ExecutionRole"]):
        given = gives & set(as_list(statement["Action"]))
        if statement["Effect"] == "Allow" and given:
            found |= given
            assert statement["Condition"] == {
                "StringEquals": {"iam:PermissionsBoundary": {"Ref": "AppBoundary"}}
            }
    assert found == gives


def test_a_deploy_cannot_lift_the_boundary_or_change_githubs_roles(access):
    role = roles(access)["ExecutionRole"]
    lifts = {
        "iam:PutRolePermissionsBoundary",
        "iam:DeleteRolePermissionsBoundary",
        "iam:CreatePolicyVersion",
        "iam:SetDefaultPolicyVersion",
        "iam:DeletePolicy",
    }
    assert not allowed_actions(role) & lifts
    denies = [s for s in statements(role) if s["Effect"] == "Deny"]
    assert [(s["Action"], s["Resource"]["Sub"].split(":")[-1]) for s in denies] == [
        ("iam:*", "role/${AppStackName}-github-*")
    ]
    # The Deny works by name, so every role here must carry the protected prefix.
    for name, properties in roles(access).items():
        assert properties["RoleName"]["Sub"].startswith("${AppStackName}-github-"), name


def test_a_deploy_cannot_delete_or_read_data(access):
    assert not allowed_actions(roles(access)["ExecutionRole"]) & {
        "dynamodb:DeleteTable",
        "dynamodb:GetItem",
        "dynamodb:Query",
        "dynamodb:Scan",
        "dynamodb:PutResourcePolicy",
        "cognito-idp:DeleteUserPool",
        "secretsmanager:DeleteSecret",
        "secretsmanager:GetSecretValue",
        "lambda:AddPermission",
    }


BOUNDARY_NAME = {
    "Sub": "arn:${AWS::Partition}:iam::${AWS::AccountId}:policy/${AWS::StackName}-boundary"
}


def test_every_role_of_the_app_carries_the_boundary(access, app):
    name = access["Resources"]["AppBoundary"]["Properties"]["ManagedPolicyName"]
    assert name == {"Sub": "${AppStackName}-boundary"}  # the name the app refers to
    for role_name, role in roles(app).items():
        assert role.get("PermissionsBoundary") == BOUNDARY_NAME, role_name
    # SAM writes the functions' roles itself, so they get it from Globals.
    assert app["Globals"]["Function"]["PermissionsBoundary"] == BOUNDARY_NAME


def test_the_apps_roles_trust_only_aws_services_in_this_account(app):
    """IAM can't enforce this on a deploy, so a role open to an outside account must fail here."""
    for name, role in roles(app).items():
        for statement in role["AssumeRolePolicyDocument"]["Statement"]:
            assert set(statement["Principal"]) == {"Service"}, name
            condition = statement["Condition"]["StringEquals"]
            assert condition["aws:SourceAccount"] == {"Ref": "AWS::AccountId"}, name
    for name, resource in app["Resources"].items():
        if resource["Type"] == "AWS::Serverless::Function":
            # Either would replace the role SAM writes, which only Lambda can take.
            assert not {"Role", "AssumeRolePolicyDocument"} & set(resource["Properties"]), name


def test_a_deploy_reaches_only_our_user_pool(access):
    by_sid = {s["Sid"]: s for s in statements(roles(access)["ExecutionRole"])}
    assert by_sid["SignInSettings"]["Resource"]["Sub"].endswith(":userpool/${UserPoolId}")
    pattern = re.compile(access["Parameters"]["UserPoolId"]["AllowedPattern"])
    assert pattern.match("eu-central-1_AbC123")
    assert not pattern.match("*")


def test_the_boundary_covers_what_the_app_asks_for(access, app):
    """A missing action deploys fine and fails only when a customer needs it. Fail here instead."""
    boundary = access["Resources"]["AppBoundary"]["Properties"]["PolicyDocument"]["Statement"]
    ceiling = {a for s in boundary for a in as_list(s["Action"])}
    functions = [
        r["Properties"]
        for r in app["Resources"].values()
        if r["Type"] == "AWS::Serverless::Function"
    ]
    asked = set().union(*(allowed_actions(r) for r in roles(app).values()))
    for function in functions:
        for policy in function.get("Policies", []):
            asked |= {a for s in policy["Statement"] for a in as_list(s["Action"])}
    assert asked
    assert not {a for a in asked if not any(fnmatchcase(a, c) for c in ceiling)}


def test_the_boundary_never_allows_managing_access(access):
    boundary = access["Resources"]["AppBoundary"]["Properties"]["PolicyDocument"]["Statement"]
    actions = {a for s in boundary for a in as_list(s["Action"])}
    assert not [
        a for a in actions if "*" in a or a.split(":")[0] in {"iam", "sts", "organizations"}
    ]
