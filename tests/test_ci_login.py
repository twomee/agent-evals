"""Signing in as the CI test customer, and the eval run that uses it."""

import json
from pathlib import Path

import pytest
from agent_from_scratch.shared.evals import load_tasks
from cfn_yaml import load_template

from evaluation import run
from evaluation.ci_login import SECRET_NAME, SignInError, sign_in
from evaluation.client import Invocation

ROOT = Path(__file__).resolve().parents[1]
LOGIN = {"username": "ci-eval@example.com", "password": "generated-in-aws"}


class Secrets:
    def get_secret_value(self, SecretId):  # noqa: N803 - boto3's spelling
        assert SecretId == "agent-evals-dev-github-ci-user"  # noqa: S105
        return {"SecretString": json.dumps(LOGIN)}


class Cognito:
    def __init__(self, response):
        self.response = response

    def initiate_auth(self, **request):
        self.request = request
        return self.response


def test_the_token_comes_from_the_secrets_login():
    cognito = Cognito({"AuthenticationResult": {"AccessToken": "the-token"}})
    assert sign_in(Secrets(), cognito, "agent-evals-dev", "client") == "the-token"
    assert cognito.request["AuthParameters"] == {
        "USERNAME": LOGIN["username"],
        "PASSWORD": LOGIN["password"],
    }


def test_anything_but_a_token_is_an_error_without_the_password():
    with pytest.raises(SignInError, match="NEW_PASSWORD_REQUIRED") as error:
        sign_in(
            Secrets(), Cognito({"ChallengeName": "NEW_PASSWORD_REQUIRED"}), "agent-evals-dev", "c"
        )
    assert LOGIN["password"] not in str(error.value)


def test_the_name_matches_the_secret_in_the_access_stack():
    access = load_template(ROOT / "infra" / "github-access.template.yaml")
    name = access["Resources"]["CiUserSecret"]["Properties"]["Name"]["Sub"]
    assert SECRET_NAME.format(stack="${AppStackName}") == name


def test_a_ci_run_uses_that_token_and_writes_where_it_is_told(monkeypatch, tmp_path, capsys):
    monkeypatch.delenv("TOKEN", raising=False)
    monkeypatch.setattr(run.boto3, "client", lambda name, **_: name)
    outputs = {"UserPoolClientId": "c", "AgentRuntimeArn": "arn-1", "ScratchRuntimeArn": "arn-2"}
    monkeypatch.setattr(run, "stack_outputs", lambda *_: outputs)
    monkeypatch.setattr(run, "sign_in", lambda *_: "the-token")
    monkeypatch.setattr(run, "wait_for_trajectories", lambda *_: {})
    tokens = []

    def throttled(tasks, arns, token, k, **kwargs):
        tokens.append(token)
        reply = Invocation("s", 429, None, 0.1, "throttled")
        return [(agent, task.id, reply) for task in tasks for agent in arns for _ in range(k)]

    monkeypatch.setattr(run, "run_all", throttled)
    out = tmp_path / "eval"
    assert run.main(["--k", "1", "--gate", "--ci-user", "--out", str(out)]) == 4  # INCONCLUSIVE
    assert tokens == ["the-token"]
    assert "INCONCLUSIVE" in (out / "summary.md").read_text()
    saved = (out / "runs.jsonl").read_text()
    assert len(saved.splitlines()) == 2 * len(load_tasks(ROOT / "evals" / "tasks.json"))
    printed = capsys.readouterr()
    assert "the-token" not in saved + printed.out + printed.err
