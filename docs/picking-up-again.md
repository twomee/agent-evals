# Picking the project up again

Written 2026-12-26, when the work stopped. Start here, then read [`STATUS.md`](../STATUS.md) (what was
built and measured) and [`DECISIONS.md`](../DECISIONS.md) (why, and what each choice cost).

## Where it stopped

Everything planned is built, merged and deployed. No open issues, no half-done work. The last merge that
changed the app ([PR 30](https://github.com/twomee/agent-evals/pull/30)) was deployed and passed the gate,
60/60 for each agent.

| What | Where |
|---|---|
| The app: three agents, Gateway, tool, tables, sign-in | stack `agent-evals-dev`, from `template.yaml` |
| GitHub's access to AWS, and the CI customer's password | stack `agent-evals-github-access`, from `infra/`, deployed by hand |
| The bucket with the agents' zips | stack `aws-sam-cli-managed-default`, made by SAM |
| The model | Amazon Nova 2 Lite, called in `il-central-1`; everything else is in `eu-central-1` |

The whole system:

![How it all fits together](design/whole-system.png)

One question, step by step:

![How one question is answered](design/zoom-question.png)

How a deploy gets in:

![How a deploy gets into AWS](design/zoom-deploy.png)

To review what the project taught, read the [memory map](memory-map.pdf).

## Is it still working?

Setup on a new computer is in the [README](../README.md#setup). You also need an AWS login of your own.
Two files are not in git and are easy to make again: `.env` (copy `.env.example`) and `samconfig.toml`
(`sam deploy --guided`).

1. The code: `uv run pytest --cov`. No AWS needed.
2. The deployed agents, one question each, as the CI customer. From `src/`:

   ```bash
   uv run python -m evaluation.run --agents strands,scratch,langgraph --tasks-only shipped --k 1 --ci-user
   ```

3. Everything, with a fresh deploy: GitHub → Actions → **Deploy and eval** → Run workflow. About 17 minutes.

If months have passed, expect old dependency PRs from Dependabot and perhaps a retired model or Python
version. Do those first, one at a time: each merge is checked by the gate.

## What it costs

Measured on 2026-12-26, before tax:

| | |
|---|---|
| Doing nothing | about $0.80 a month, for two secrets |
| One gate run (120 questions) | about $0.35: $0.18 for the Runtimes, and about $0.15 for the model |

Every merge that changes more than docs starts a gate run. Before the idle time went from 15 minutes to
2 (decision 59) the Runtimes' part was $1.05.

## Before you change something

- **A merge to `main` deploys.** Only `**.md` and `docs/**` don't.
- **`infra/github-access.template.yaml` is deployed by hand, before the merge that needs it.** CI never does
  it. A new AWS service, or a new kind of resource, needs this first.
- **For permissions, check the action and the resource it is checked on.** Creating a Runtime is checked on
  `runtime/*`, before it has a name; updating one is not. Two deploys failed on this.
- **After changing `template.yaml`, run `sam build` before `sam deploy`**, or the old template is deployed.
- **A new Runtime's log group keeps logs forever.** Set it to 30 days by hand.
- **No conversation text in traces or logs.** A new library may turn on tracing of its own, as
  `aws_langchain` did. Check the spans of a real question, not only the settings.
- **The gate reads words.** When a run fails, read the answer before you blame the agent.
- **Locally, a clash on port 8080 is silent:** your question, with its token, goes to whatever else listens
  there. Use `LOCAL_PORT`. How to run each agent locally is at the top of its `main.py`.

## Left open

Not needed, and nothing depends on them.

| Idea | What is known |
|---|---|
| A faster gate | The limit is this account's Bedrock quota, 20 requests a minute for Nova 2 Lite in `il-central-1` (AWS's default is 2,000). Raise it first. Then branch `45-parallel-eval` ([PR 46](https://github.com/twomee/agent-evals/pull/46), closed, not merged) asks 4 questions at a time. It is older than the LangGraph agent. It also holds decision 54, which is why that number is missing |
| LangGraph in the gate | Left out for time (decision 58). Add it to the gate's `--agents` once the gate is faster |
| Answer when memory is down | Today the customer gets a 503. The options are in [issue 44](https://github.com/twomee/agent-evals/issues/44) |
| Strands refused after a correct lookup | In 2 of 5 runs of `remembers-the-order` it found the order, then wouldn't say what was in it. Never explained |
| Move harder tasks into the gate | A task moves after 5/5 for both agents in two evals in a row (decision 51) |
| An MCP server of our own as a tool | Never started |
| LLM judge, cache, production environment | In the first plan, never started. The word-based graders were enough |

## Taking it down

Not tried yet. This order follows from the templates:

1. Delete the stack `agent-evals-dev`. The user pool, the orders table and the trace secret stay on
   purpose. The role CloudFormation uses can't delete tables, so expect it to stop at `SessionsTable`:
   delete that table by hand, then try again.
2. Delete by hand what stayed, if you mean it. A new user pool gives every user a new id, so old orders
   no longer match anyone (ADR 0002).
3. Delete `agent-evals-github-access` **last**. The app's roles use its boundary, and CloudFormation uses its
   role to delete the app.
4. Delete the Runtimes' log groups, and the zips in the SAM bucket.
