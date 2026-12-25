"""Guardrails on the workflow that holds AWS credentials (.github/workflows/deploy-eval.yml)."""

import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
PINNED = re.compile(r"^[\w.-]+/[\w.-]+@[0-9a-f]{40}$")


@pytest.fixture(scope="module")
def workflow():
    text = (ROOT / ".github" / "workflows" / "deploy-eval.yml").read_text()
    # YAML 1.1 reads the bare key `on` as True.
    return {("on" if key is True else key): value for key, value in yaml.safe_load(text).items()}


def script(job):
    return "\n".join(step.get("run", "") for step in job["steps"])


def test_only_main_deploys_never_a_pull_request(workflow):
    assert set(workflow["on"]) == {"push", "workflow_dispatch"}
    assert workflow["on"]["push"]["branches"] == ["main"]
    for name in ("build", "deploy"):
        assert workflow["jobs"][name]["if"] == "github.ref == 'refs/heads/main'", name


def test_only_the_deploy_job_declares_the_environment(workflow):
    # The environment is what gets the deploy role. The eval job must stay without it.
    declared = {name for name, job in workflow["jobs"].items() if "environment" in job}
    assert declared == {"deploy"}


def test_two_runs_never_overlap_and_a_deploy_is_never_cut_off(workflow):
    assert workflow["concurrency"] == {"group": "agent-evals-dev", "cancel-in-progress": False}
    assert not [name for name, job in workflow["jobs"].items() if "concurrency" in job]


def test_actions_that_run_next_to_credentials_are_pinned_to_a_commit(workflow):
    used = [s["uses"] for job in workflow["jobs"].values() for s in job["steps"] if "uses" in s]
    assert used
    assert not [action for action in used if not PINNED.match(action)]


def test_building_happens_in_a_job_that_cannot_reach_aws(workflow):
    # id-token is per job: any code that runs in the job can use it, before or after the login.
    build, deploy = workflow["jobs"]["build"], workflow["jobs"]["deploy"]
    assert workflow["permissions"] == {}
    assert build["permissions"] == {"contents": "read"}
    assert "environment" not in build
    assert "package_agent" in script(build) and "sam build" in script(build)
    assert deploy["needs"] == "build"
    assert deploy["permissions"] == {"id-token": "write"}  # it can't even check out the repo
    assert not re.search(r"package_agent|sam build|python|\buv\b|checkout", str(deploy["steps"]))


def test_the_deploy_works_as_the_execution_role(workflow):
    assert '--role-arn "$EXECUTION_ROLE"' in script(workflow["jobs"]["deploy"])


def test_the_eval_runs_after_the_deploy_with_the_full_gate(workflow):
    job = workflow["jobs"]["eval"]
    assert job["needs"] == "deploy"
    assert "--k 5 --gate --ci-user" in script(job)
    assert 'exit "$code"' in script(job)
    assert not [s for s in job["steps"] if "continue-on-error" in s]


def test_the_account_id_is_masked_in_every_job(workflow):
    for name in ("deploy", "eval"):
        job = workflow["jobs"][name]
        logins = [s for s in job["steps"] if "configure-aws-credentials" in s.get("uses", "")]
        assert [s["with"]["mask-aws-account-id"] for s in logins] == [True], name


def test_docs_are_skipped_but_never_the_agents_or_the_eval(workflow):
    assert workflow["on"]["push"]["paths-ignore"] == ["**.md", "docs/**"]


def test_the_account_id_is_out_of_the_results_before_they_are_published(workflow):
    steps = workflow["jobs"]["eval"]["steps"]
    position = {s["name"]: i for i, s in enumerate(steps) if "name" in s}
    upload = next(i for i, s in enumerate(steps) if "upload-artifact" in s.get("uses", ""))
    cleaned = position["Take the account id out of the results"]
    assert cleaned < position["Show the summary"] < upload


def test_a_failure_before_a_pipe_stops_the_job(workflow):
    assert workflow["defaults"]["run"]["shell"] == "bash"  # explicit bash means pipefail
