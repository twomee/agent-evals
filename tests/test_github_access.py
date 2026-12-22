"""Guardrails on who GitHub Actions may be in AWS (infra/github-access.template.yaml)."""

import re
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


def test_only_main_can_assume_a_role(access):
    assert roles(access)
    for name, role in roles(access).items():
        for statement in role["AssumeRolePolicyDocument"]["Statement"]:
            assert statement["Principal"] == {"Federated": {"Ref": "GitHubProvider"}}, name
            # Exactly these two, exactly equal. StringLike, or no sub, would let in other
            # branches, pull requests, or any repo on GitHub.
            assert statement["Condition"] == {
                "StringEquals": {
                    f"{ISSUER}:aud": "sts.amazonaws.com",
                    f"{ISSUER}:sub": {"Sub": "${RepoSubject}:ref:refs/heads/main"},
                }
            }, name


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
