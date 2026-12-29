# agent-evals

An AI support agent on AWS, and the eval system that decides whether a change to it may ship.

- **The agent** answers questions like *"Where is my order 123?"*. It runs on Amazon Bedrock AgentCore
  and calls tools (Lambda functions) to read real data.
- **The evals** send a set of test questions to the agent, score the answers, and fail the deploy
  if a change makes the agent worse.

**Finished and deployed** (2026-12-26). Coming back to it? Start with
[Picking the project up again](docs/picking-up-again.md).

Everything runs in **eu-central-1 (Frankfurt)**. See [ADR 0001](docs/adr/0001-region-eu-central-1.md).

## Phase 1 design (drawn first)

One request: a signed-in user asks about their order.

![Phase 1: ask about an order](docs/design/phase1-ask-about-an-order.png)

The first hand drawing. The current version, with the interceptor and the model region, is
[`phase1-ask-about-an-order.excalidraw`](docs/design/phase1-ask-about-an-order.excalidraw)
(open it at excalidraw.com → ☰ → Open).

| # | Hop | What travels |
|---|---|---|
| 1 | User → Cognito | Sign in, get a JWT |
| 2 | User → AgentCore Runtime | JWT + the question |
| 3 | Agent → Bedrock (**il-central-1**) | The conversation; the model picks a tool |
| 4 | Agent → AgentCore Gateway | `get_order` with `orderId` from the model, plus the JWT |
| 5 | Gateway → Interceptor Lambda | Tool arguments + the validated JWT |
| 5b | Interceptor → Lambda `get_order` | `orderId` + `userId` overwritten with the JWT `sub` |
| 6 | Lambda → DynamoDB `Orders` | `GetItem` by `userId` + `orderId` |

The one rule this design exists to protect: **the model chooses *what* to look up, never *for whom*.**
See [ADR 0002](docs/adr/0002-identity-from-jwt-not-model.md).

## Phases

| Phase | Adds | Status |
|---|---|---|
| 1. Agent | Cognito, AgentCore Runtime + Gateway, one tool, IAM written by hand | Done (#1, #3, #5, #11) |
| 2. Eval runner | 12 tasks, 5 runs each, graded from the answer and the traces | Done (#15), as a command: Step Functions, SQS and an LLM judge weren't needed |
| 3. CI eval gate | GitHub Actions → AWS with OIDC, red when the agents get worse | Done (#26), dev only |
| 4. Cache | VPC + ElastiCache, with its cost measured | Dropped |

Added on the way: the same agent as a hand-built loop (#15) and in LangGraph (#49), harder tasks (#41), and
a check that a status is never sent from memory (#47).

Ideas carried over from [evalkit](https://github.com/twomee/model-eval): graders, a judge panel,
and never grading with half the panel when a model is rate limited.

## Setup

Requirements: Python 3.12+, [uv](https://docs.astral.sh/uv/), AWS SAM CLI.

```bash
uv sync                      # create .venv with the dev tools
uv run pre-commit install    # lint, format and secret scan before every commit
uv run pytest --cov          # tests + coverage (fails under 80%)
cp .env.example .env         # local settings; .env is gitignored
```

## Deploy

The agent runs on AgentCore Runtime from a code zip in S3, which SAM does not upload for you.
So build and upload it first:

```bash
uv run python scripts/package_agent.py          # prints: s3 key: agent/<hash>.zip
aws s3 cp build/agent.zip s3://<bucket>/<s3 key>
```

`<bucket>` can be the SAM managed bucket (`SourceBucket` output of the
`aws-sam-cli-managed-default` stack). The key is the zip's hash, so new code is a new key and
CloudFormation sees the change; old keys stay in S3 for rollbacks. Then:

```bash
sam build
sam deploy --guided          # stack name: agent-evals-dev, region: eu-central-1
```

Answer `AllowPasswordSignInFromCli=true` in dev to get test tokens from the CLI. Keep it
`false` in prod. `--guided` saves your answers to `samconfig.toml`, which is gitignored.
For a new zip after that, pass all overrides again (they replace the saved ones):
`sam deploy --parameter-overrides AllowPasswordSignInFromCli=true AgentCodeBucket=<bucket> AgentCodeKey=<s3 key> ScratchCodeKey=<scratch s3 key>`

**After any change to `template.yaml`, run `sam build` first.** `sam deploy` deploys the
built copy in `.aws-sam/build/`, not `template.yaml`. Skipping the build deploys the old
template (seen 2026-12-11: the new zip needed `SESSIONS_TABLE`, the stale template didn't set
it, the Runtime exited at start-up, and CloudFormation rolled back).

There are three agents and two zips: the Strands agent (`package_agent.py`, key `agent/...`), and
the hand-built and LangGraph agents, which share one (`package_agent.py --agent scratch`, key
`scratch/...`). Those two are the same code around a different loop, picked by `AGENT_LOOP`.

The LangGraph loop (`src/langgraph_agent/graph.py`) checks the answer inside the graph:

```mermaid
graph LR
  start([question]) --> model
  model -->|asked for a tool| tools --> model
  model -->|answered| check_status
  check_status -->|status nobody looked up, once| model
  check_status -->|fine, or replaced| done([reply])
```

It isn't in the gate. Evaluate it by hand, from `src/`:

```bash
uv run python -m evaluation.run --agents langgraph --k 1 --ci-user
```

**`sam delete` does not delete the user pool.** It has `DeletionPolicy: Retain`, because a new
pool gives every user a new `sub` (ADR 0002). Delete it by hand when you really mean it:
Cognito console → User pools → the pool → **Delete**.

### GitHub's access to AWS (once per account, by hand)

GitHub Actions gets short-lived credentials through OIDC; no access key is stored. The provider
and the roles are their own stack, [`infra/github-access.template.yaml`](infra/github-access.template.yaml),
which **CI never deploys**: a pipeline that can edit its own trust policy can let anyone in.

```bash
aws cloudformation deploy --stack-name agent-evals-github-access --template-file infra/github-access.template.yaml --capabilities CAPABILITY_NAMED_IAM --region eu-central-1 --parameter-overrides ArtifactBucket="$(aws cloudformation describe-stack-resource --region eu-central-1 --stack-name aws-sam-cli-managed-default --logical-resource-id SamCliSourceBucket --query StackResourceDetail.PhysicalResourceId --output text)" UserPoolId="$(aws cloudformation describe-stacks --region eu-central-1 --stack-name agent-evals-dev --query "Stacks[0].Outputs[?OutputKey=='UserPoolId'].OutputValue" --output text)"
```

Deploy it **before** the app: the app's roles carry a permissions boundary that this stack creates. On a new account
there is no user pool yet: leave out `UserPoolId`, deploy the app, then run the full command.

| Role | Who can take it | What it can do |
|---|---|---|
| `…-github-eval` | a job on `main` | read the stack, the traces and the CI test customer's login |
| `…-github-deploy` | a job on `main` that declares `environment: dev` | upload code, start a deploy of the app stack |
| `…-github-execution` | CloudFormation only | change the app's resources; not delete tables, user pools or secrets |

`…-boundary` is the most any role of the app can do, whatever its own policy says. **When the app
starts using a new AWS service**, add it to the execution role and the boundary here first, and
deploy this stack by hand. An `AccessDenied` that ends in "no permissions boundary allows" means
the boundary is what's missing.

Put the `EvalRoleArn`, `DeployRoleArn` and `ExecutionRoleArn` outputs in the GitHub repository
secrets `AWS_EVAL_ROLE_ARN`, `AWS_DEPLOY_ROLE_ARN` and `AWS_EXECUTION_ROLE_ARN`, then start the **AWS access check** workflow: it must
pass on `main` and be refused on any other branch.

### The customer CI signs in as (once, by hand)

The eval asks its questions as a real customer: `ci-eval@example.com`, with its own test orders.
Secrets Manager generates the password (in the access stack), so nobody ever sees it. After
deploying both stacks, create the user from it, with your own AWS login:

```bash
uv run python scripts/setup_ci_user.py
```

It ends by signing in, so a success message means the eval job can too. Run it again when the user
pool or the secret is replaced; it also puts changed test orders back.

### Get a token for a test user (dev)

Create the user in the console (User pool → Users → Create user), then in a terminal:

```bash
read -p "Email: " EMAIL; read -s -p "Password: " PW; echo
TOKEN=$(aws cognito-idp initiate-auth --region eu-central-1 --client-id <UserPoolClientId output> --auth-flow USER_PASSWORD_AUTH --auth-parameters USERNAME="$EMAIL",PASSWORD="$PW" --query AuthenticationResult.AccessToken --output text); unset PW
```

The password is read hidden, so it never lands in shell history. It is the **access token**:
the agent's authorizer checks its `client_id` claim (an ID token has `aud` instead).

### Call the deployed agent

The Runtime accepts only Cognito access tokens from our app client, so the call is plain HTTPS
with a bearer token (the `aws bedrock-agentcore invoke-agent-runtime` CLI signs with IAM, which
the Runtime now rejects):

```bash
ARN=<AgentRuntimeArn output>
URL="https://bedrock-agentcore.eu-central-1.amazonaws.com/runtimes/$(jq -rn --arg a "$ARN" '$a|@uri')/invocations?qualifier=DEFAULT"
curl -s -X POST "$URL" -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' -H "X-Amzn-Bedrock-AgentCore-Runtime-Session-Id: $(uuidgen)" -d '{"prompt":"Where is my order 123?"}'
```

### Evaluate the deployed agents

With a test user's token in `$TOKEN`, from `src/`:

```bash
uv run python -m evaluation.run --k 5 --gate
```

`--gate` applies the rule in [`evals/gate.json`](evals/gate.json): critical tasks pass every run,
and all runs of an agent reach 95%. It also works on saved runs: `--regrade <folder> --gate`.

| Result | Exit code | Meaning | What to do |
|---|---|---|---|
| PASS | 0 | good enough, whatever the unclear runs would have been | ship |
| FAIL | 3 | not good enough, even if every unclear run had passed | fix the agent |
| INCONCLUSIVE | 4 | infrastructure failures decide the result | run it again |

### Harder tasks, outside the gate

[`evals/capability.json`](evals/capability.json) holds conversations the agents may fail: memory,
stale data, a tool that fails. Run it by hand, from `src/`:

```bash
uv run python -m evaluation.run --suite capability --k 5
```

It names why a conversation failed (`asked_again`, `answered_from_memory`, ...). `setup_broken`
means that the test data is wrong, not the agent: order 500 must exist and break `get_order`.
`scripts/seed_eval_orders.py` adds it for your `$TOKEN`, `scripts/setup_ci_user.py` for `--ci-user`.
Design: [`docs/design/2026-12-25-harder-evals.md`](docs/design/2026-12-25-harder-evals.md).

### After every merge: deploy and eval

[`deploy-eval.yml`](.github/workflows/deploy-eval.yml) runs on every merge to `main` that changes
more than docs: it builds everything, deploys to `agent-evals-dev`, signs in as the CI customer,
runs the eval above and applies the gate. PASS is green; FAIL and INCONCLUSIVE are red. The
summary is on the run's page, and every answer is in its `eval-results` file (for `--regrade`).

- **INCONCLUSIVE:** use "Re-run failed jobs". It runs only the eval again, without a new deploy.
- **FAIL:** dev keeps the bad version until the next merge. Nothing is rolled back.
- After the first run, CloudFormation uses the execution role for your own `sam deploy` too.
  A change that role may not make (a new AWS service, for example) fails until the access stack
  allows it.

## Project rules

- Every change starts as a GitHub issue; branches and commits carry the issue number (`#4 add get_order tool`).
- No direct commits to `main`: branch, PR, all CI checks green, then merge.
- CI runs lint, tests with coverage, secret scan (gitleaks) and dependency audit (pip-audit) on every
  PR, on every push to `main`, and weekly. It also lints, validates and builds the SAM template.
- Secrets never live in the repo. Deploy settings (`samconfig.toml`) stay local and gitignored.

## Decisions

- [ADR 0001: Run everything in eu-central-1](docs/adr/0001-region-eu-central-1.md)
- [ADR 0002: User identity comes from the JWT, never from the model](docs/adr/0002-identity-from-jwt-not-model.md)

## Learning notes

- [Memory map](docs/memory-map.pdf): the whole project in 10 pages, to review from. One core line, the key
  words and a diagram for each part, what broke and why, and the full diagrams. Built by
  [`docs/memory-map/build.py`](docs/memory-map/build.py).
- [AgentCore workshop notes](docs/agentcore-workshop-notes.md): what each lab taught and where it
  goes in this project. Diagram: [`agentcore-workshop.excalidraw`](docs/design/agentcore-workshop.excalidraw).
