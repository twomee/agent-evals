"""Guardrails on the workflow that holds AWS credentials (.github/workflows/deploy-eval.yml)."""

import os
import re
import shutil
import subprocess
import tarfile
from pathlib import Path

import pytest
import yaml
from cfn_yaml import load_template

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
    assert not re.search(r"package_agent|sam build|python|\buv\b", str(deploy["steps"]))


def step(job, name):
    return next(s["run"] for s in job["steps"] if s.get("name") == name)


def bash(run, cwd):
    return subprocess.run(  # noqa: S603 - our own workflow's script
        ["/bin/bash", "-eo", "pipefail", "-c", run],
        cwd=cwd,
        env=os.environ | {"RUNNER_TEMP": str(cwd)},
        capture_output=True,
        text=True,
    )


def test_the_template_comes_from_the_commit_and_only_the_code_from_the_build(workflow, tmp_path):
    deploy = workflow["jobs"]["deploy"]
    checkout = next(s for s in deploy["steps"] if "actions/checkout" in s.get("uses", ""))
    assert checkout["with"]["sparse-checkout"] == "template.yaml"
    # The build decides what is in the artifact, so it must not land on the reviewed files.
    download = next(s for s in deploy["steps"] if "download-artifact" in s.get("uses", ""))
    assert download["with"]["path"] == "${{ runner.temp }}/artifact"
    assert "--template-file deploy.yaml" in script(deploy)

    shutil.copy(ROOT / "template.yaml", tmp_path)
    assert (
        bash(step(deploy, "Point the reviewed template at the built code"), tmp_path).stderr == ""
    )
    expected = load_template(ROOT / "template.yaml")
    functions = [n for n, r in expected["Resources"].items() if r["Type"].endswith("::Function")]
    assert functions
    for name in functions:
        expected["Resources"][name]["Properties"]["CodeUri"] = f"bundle/functions/{name}"
    assert load_template(tmp_path / "deploy.yaml") == expected  # and nothing else changed


@pytest.mark.parametrize("kind", ["none", "symlink", "hard link"])
def test_a_bundle_with_links_is_refused(workflow, tmp_path, kind):
    source = tmp_path / "source"
    source.mkdir()
    (source / "code.py").write_text("x = 1")
    if kind == "symlink":
        (source / "link").symlink_to("/etc/hostname")
    if kind == "hard link":
        (source / "link").hardlink_to(source / "code.py")
    (tmp_path / "artifact").mkdir()
    with tarfile.open(tmp_path / "artifact" / "bundle.tgz", "w:gz") as tar:
        tar.add(source, arcname="functions")
    result = bash(step(workflow["jobs"]["deploy"], "Unpack the code, plain files only"), tmp_path)
    assert (result.returncode == 0) == (kind == "none"), result.stdout


def test_zip_names_from_the_build_are_checked_before_use(workflow):
    deploy = script(workflow["jobs"]["deploy"])
    assert deploy.index("^agent/[0-9a-f]{16}") < deploy.index("aws s3 cp")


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


@pytest.mark.parametrize("name", ["deploy-eval.yml", "aws-access-check.yml"])
def test_role_arns_are_secrets_so_the_public_log_never_shows_the_account(name):
    # GitHub prints a step's inputs before the AWS action starts masking. A secret is masked from
    # the first line; a variable is printed as it is.
    text = (ROOT / ".github" / "workflows" / name).read_text()
    assert "secrets.AWS_EVAL_ROLE_ARN" in text
    assert "vars." not in text


def test_the_deploy_log_leaves_out_the_stack_outputs_but_still_fails(workflow, tmp_path):
    deploy = script(workflow["jobs"]["deploy"])
    assert deploy.index("::add-mask::$bucket") < deploy.index("aws s3 cp")
    hide = (
        re.search(r"sam deploy .+\|\n(?: *#.*\n)* *(sed -u .+)", deploy, re.DOTALL).group(1).strip()
    )
    log = """UPDATE_COMPLETE AWS::Lambda::Function
CloudFormation outputs from deployed stack
Value   https://tools.gateway.example/mcp
Successfully created/updated stack - agent-evals-dev"""
    shown = bash(f"cat <<'LOG' | {hide}\n{log}\nLOG", tmp_path)
    assert shown.stdout.splitlines() == [log.splitlines()[0], log.splitlines()[-1]]
    assert bash(f"false | {hide}", tmp_path).returncode != 0  # a failed deploy stays failed
