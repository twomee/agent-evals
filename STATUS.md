# STATUS

_Updated 2026-12-26. Coming back to the project? Start with `docs/picking-up-again.md`._

## Where it stands: finished

Everything planned is built and runs in `agent-evals-dev` (eu-central-1). The whole system in one
picture: `docs/design/whole-system.png`. Zoom-ins: `zoom-deploy.png` (the three locks) and
`zoom-question.png` (one question, step by step).

- **Three agents do the same job**, each on its own AgentCore Runtime: Strands, the hand-built loop
  and LangGraph. Same model, tool, session memory and rules; only the loop differs.
- **The gate** deploys every merge to dev and asks Strands and the hand-built agent 12 questions, 5
  times each. Last run (2026-12-26): PASS, 60/60 for both.
- **LangGraph is not in the gate** (decision 58). By hand:
  `uv run python -m evaluation.run --agents langgraph --k 1 --ci-user`.

Left out on purpose: an MCP server of our own as one more tool, and a higher Bedrock quota (20
requests a minute is what makes the eval slow).

The sections below are the record of each phase, as measured then.

## Phase 1 pieces

| Piece | Job |
|---|---|
| Cognito | signs the user in, issues the access token |
| AgentCore Runtime (Strands + Nova 2 Lite) | accepts only our tokens; one agent per request |
| AgentCore Gateway | holds the tools; checks the token again |
| Interceptor (Lambda) | sets every tool call's `userId` to the token's `sub` |
| get_order (Lambda) + Orders (DynamoDB) | reads one order by `userId` + `orderId` |

Flow diagram: `docs/design/phase1-gateway-steps.png`.

## Track B: the 4 JWT questions (answered 2026-12-04)

1. **Who issues the token, where is it validated, why there?**
   Cognito issues and signs it. It is validated at every entry point that can be reached on
   its own: the Runtime (before any model cost) and the Gateway (it can be called directly).
2. **Token expires mid-run?**
   The Gateway rejects the tool call (before the interceptor runs), the model gets a tool error
   and the run fails halfway. Rare here (60 min token, runs take seconds). Fix: the client
   refreshes with its refresh token and retries; the agent has no refresh token, by design.
3. **User's token or agent's token for tools?**
   The user's. An agent identity could read every user's data, so a prompt injection could
   too. The user's token limits the tool to that user. Machine identities (IAM roles) are for
   infrastructure: calling the model, invoking Lambdas.
4. **Lambda authorizer instead of the Gateway's check?**
   Only for checks the built-in one can't do (e.g. "is this user blocked in our DB"). Cost:
   latency on every request and custom auth code where every bug is a hole. (Lambda authorizers
   are an API Gateway feature; in AgentCore, custom logic goes in the interceptor.)

## Phase 3: the hand-built loop on AWS (issue #15)

| Step | State |
|---|---|
| 1. Bedrock adapter (`src/scratch_agent/bedrock_llm.py`), run locally | done, run on real Bedrock (Nova 2 Lite) |
| 2. The loop as a second agent on the Runtime | done: deployed from `template.yaml` (`ScratchRuntime`), 200 answered, 2 turns |
| 3. Session memory in DynamoDB | done: `SessionsTable` in `template.yaml`, deployed, tested over 3 turns |
| 4. Traces to CloudWatch (OpenTelemetry) | done: both agents traced, ids HMAC'd, no conversation in telemetry |
| 5. The eval against both deployed agents | done: 12 tasks x 5 runs x 2 agents, trajectory from traces |

### Step 1 results (2026-12-10, "What is 17% of 230?")

| Run | Turns | Input tokens | Result |
|---|---|---|---|
| With 3 tools | 2 | 2,320 (~1,150 per turn) | called `calculate`, answered 39.1 |
| `--no-tools` | 1 | 103 | wrote a fake tool call as text; the loop said `answered` |

- **The tools cost ~1,050 input tokens per turn**, about 10x the question and system prompt.
  Likely mostly Bedrock's own tool-use instructions, not our schemas (not yet measured).
- **The prompt named tools that weren't sent, so the model invented one.** `answered` only
  means the run ended with text; only an outcome grader catches this. The prompt and the tool
  list must come from one source.

### Step 2 results (2026-12-10, "Where is my order 123?", created in the console)

- 200, `answered`, 2 turns, `orders___get_order`, 2,282 in / 46 out tokens.
- Without the header allowlist: our code answered 401, AgentCore returned it as **424**.
- Invoked before READY: AgentCore's own 500, no runtime log stream (the code never ran).

### Decided for step 2

- `get_order` is required: if it's missing from the Gateway's `tools/list`, the request fails
  with 503 before the model is called. Cost: general questions fail too while it's down.
- Gateway timeout/5xx: retry, then 503. Gateway 401/403: 401, no retry. Empty `tools/list`:
  500 and alert.

### Step 3 results (2026-12-11, built in the console first, then the template)

| Turn | Question | Model calls | Input tokens | Tool | `history_turns` |
|---|---|---|---|---|---|
| 1 | order 123 | 2 | 2,277 | `get_order` | 0 |
| 2 | follow-up | 1 | 1,162 | none | 1 |
| 3 | "order 2" | 2 | 2,531 | `get_order` | 2 |

- **Memory works, and costs:** turn 3 vs turn 1 is +254 tokens, the history paid on each call.
- **The model decides whether to call a tool, memory or not.** Turn 2 answered from the
  previous answer. Stale data is a risk to measure in step 5.
- **Deploy incident:** `sam deploy` without `sam build` deployed the old built template with
  the new zip; the Runtime exited on the missing `SESSIONS_TABLE` and CloudFormation rolled
  back. Fail-fast settings caught it before any request. README now says to build first.
- **Console drift:** the deploy replaced the console policy of the same name and the console
  env vars; the new table started empty (no data copied).

### Step 4 results so far (2026-12-13, Strands agent, console first, then the template)

- Without ADOT, AgentCore sends **metrics** only (`AWS/Bedrock-AgentCore`: Invocations, Latency,
  Errors...), no spans. With it: one trace, 14 spans, no code change.
- **Each model call has two spans**: Strands' own `chat` and botocore's auto-instrumented one.
  Summing tokens over all spans counts them twice.
- **The trace stops at the Gateway**: no span for the get_order Lambda (no context propagation).
- **~1.25 s of MCP setup per request**, 865 ms of it a failed `server/discover` (protocol version
  refused, then `initialize`): the measured cost of decision 9.
- **ADOT logged the whole conversation** (question, order data, answer) until content capture was
  turned off; Strands' span events needed a second switch (decision 27).

### Step 4: the hand-built agent's first trace vs Strands' (2026-12-13, one request each)

| | Strands | Hand-built |
|---|---|---|
| Spans | 14 (2 are Strands' `execute_event_loop_cycle`) | 15 (+ DynamoDB Query/PutItem, JWKS GET) |
| Tokens | 2,282 in / 44 out | 2,282 in / 44 out (identical) |
| `invoke_agent` (the loop) | 3,815 ms | 3,518 ms |
| Whole request | 7,856 ms | 6,567 ms |

One request each is not a measurement; step 5 runs k times. Both lose ~1.2 s to MCP setup.
- AgentCore builds each version by running the module once (`snapstart-build` role session,
  `build-logs` stream) and starts sessions from a memory snapshot: module-level code (reading
  the key) runs at build time, so a missing permission fails the version, not a request.
- IAM answers AccessDenied, not NotFound, for a secret that doesn't exist: without permission
  you can't learn whether it exists.

### Step 5 results (2026-12-13, `evals/results/20261213-175734`)

| | Strands | Hand-built |
|---|---|---|
| Runs passed (after the grader fix) | 60/60 | 60/60 |
| Reliable tasks (pass^5 = 1) | 12/12 | 12/12 |
| Avg tokens per run | 2,056 | 2,056 |
| Avg seconds per run | 4.6 | 5.0 |

- **First grading said 90% vs 92%. All 11 failures were the grader's**: "placed" matched the verb
  ("when you placed the order"), and both agents refused the injection without calling the tool
  (safe) while the task expected a lookup. Regraded on the same saved runs: 60/60 each.
- **The eval doesn't separate the two loops**: same model, prompt and tools give the same
  behavior and the same tokens. Useful as a regression gate, not yet as a comparison. To
  compare, the tasks need to be harder (multi-turn memory, ambiguity, tool failures).
- The hand-built agent is ~0.4 s slower per request: it also loads and saves the session
  (DynamoDB) and verifies the token again (JWKS), visible as their own spans.

## The eval gate (issue #26, 2026-12-22 to 2026-12-25)

- **Access:** GitHub gets short-lived credentials through OIDC, only from `main`; the deploy role also
  needs the `dev` environment. The roles are in `infra/github-access.template.yaml`, deployed by hand.
- **The first deploy from GitHub** stopped on a missing permission (expanding the SAM template), which
  left dev unchanged.
- **A false FAIL:** a correct answer said "can't find", which the word list didn't have.
- **The gate stops a worse agent:** with a prompt that asks for the customer's email first, both agents
  got 16/60 and FAIL, though the deploy itself succeeded. The gate doesn't undo a deploy.
- Found on the way: `never-asks-identity` passed 5/5 with that prompt, because its question already
  gave an email (issue #39).
- **Permissions boundary, tried in the console:** a role with `AdministratorAccess` and an S3-read
  boundary could list buckets and not tables. Without the policy, buckets were refused too: a boundary
  gives nothing, it only limits.

Known limits:

- A bad merge can still break dev, or weaken a check in the app or the gate (`evals/gate.json`). Only
  review protects those.
- The gate knows the agent's 503 by AgentCore's wording: 424 "Received error (503) from runtime" (seen
  2026-12-25, a throttled model call). If AWS changes that text, the gate says FAIL, not INCONCLUSIVE.

## Harder questions, and a status is never sent from memory (issues #41 and #47, 2026-12-25)

- The gate's questions can't tell the agents apart. Multi-turn ones showed that Strands had no memory;
  it now has the same session memory. Numbers: `docs/design/2026-12-25-harder-evals.md`.
- With memory, both agents repeated an order's status without looking it up in 9 of 10 runs. A line in the
  prompt only makes that rarer, so code checks the answer before it is sent (decision 55).

## The LangGraph agent (issue #49, 2026-12-25)

- The status check is a step of the graph, `check_status`, not a wrapper that runs the agent again.
- On dev, asked for a status a second time, it was sent back once and then looked the order up (3 model
  calls instead of 2). No conversation text in its traces or logs.
- **AWS's own LangChain tracing writes the whole conversation** onto a span; it is turned off in
  `template.yaml`.
- **Two deploys were refused** before the third worked. Creating a Runtime checks
  `CreateAgentRuntimeEndpoint` and `TagResource` on `runtime/*`, before it has a name, and our role
  allowed them only by name. Updating never needs that. Comparing the list of actions wasn't enough:
  the resource each one is checked on matters too.
- A new Runtime's log group keeps logs forever. Set to 30 days by hand, like the other two.

## What a waiting session costs (2026-12-26)

- Most of the cost of 2026-12-25 was not the model. Every eval question opens a session, a session is a
  machine of its own, and it stayed up for 15 idle minutes with its memory billed.
- With 2 minutes (decision 59), one gate run, by CloudWatch's usage metrics:

| | 15 minutes | 2 minutes |
|---|---|---|
| Memory | 54.8 GB-hours | 9.0 GB-hours |
| CPU | 0.98 vCPU-hours | 0.22 vCPU-hours |
| Cost of the Runtimes, before tax | $1.05 | $0.18 |

- **A conversation survives its machine.** Each agent was asked about order 124, its session was stopped
  (`StopRuntimeSession`), and "Sorry, what's its status?" was still answered about order 124. An answer took
  6-8 seconds on a new machine and about 3 on a warm one; part of the gap is the order lookup.
