# AgentCore workshop notes

What I built in the AWS workshop "Getting started with Amazon Bedrock AgentCore", and what
agent-evals takes from it. Diagram:
[`design/agentcore-workshop.excalidraw`](design/agentcore-workshop.excalidraw) (excalidraw.com →
☰ → Open).

The workshop agent is a customer support bot (Strands + Claude on Bedrock, us-east-1), built with
the `agentcore` CLI. The CLI writes the IAM roles, CDK and packaging for you. In agent-evals we write
that part ourselves.

## The labs in 3 lines each

| Lab | Problem | What solved it |
|---|---|---|
| 1 Runtime | An agent on a laptop isn't a service | `agentcore create`, `dev` (local), `deploy` (direct code zip) |
| 2 Memory | The agent forgets users between sessions | AgentCore Memory: SEMANTIC (facts) + SUMMARIZATION, namespaced per user |
| 3 Gateway | Every new tool means new agent code | One MCP endpoint; Lambda targets + a managed connector, auto-discovered |
| 4 Identity | Anyone could claim to be any user (a header) | `CUSTOM_JWT` on the Runtime and the Gateway, user id = JWT `sub` |
| 5 Evaluations | Dashboards are green while answers are wrong | LLM judges on live traffic (online) and on past traces (on-demand) |
| 7 Policy | The model could refund $500 | Cedar policies at the Gateway, default deny, before the Lambda runs |
| 9 Optimization | A score tells you *that* it's bad, not *how* to fix it | Recommendations from traces, then an A/B test through the Gateway |

Skipped: 6 (Flask UI), 8 (Harness, AWS-only), 10 (web search tuning).

## Tool schema (Lab 3)

A Lambda doesn't describe itself, so the Gateway needs a schema. **The model picks tools by the
`description`**, so write it for the model.

```json
[{
  "name": "check_warranty",
  "description": "Check warranty status ...",
  "inputSchema": {
    "type": "object",
    "properties": {"product_id": {"type": "string"}},
    "required": ["product_id"]
  }
}]
```

- No `"json"` wrapper inside `inputSchema`, or deploy fails.
- Lab 7 used `amount` as **integer**: it maps to Cedar `Long`, so `amount < 100` works.

## Gateway target (Lab 3)

```json
{"name": "WarrantyCheck",
 "targetType": "lambdaFunctionArn",
 "lambdaFunctionArn": {"lambdaArn": "arn:...", "toolSchemaFile": "tool/warranty_schema.json"}}
```

- Tool name the model sees: `WarrantyCheck___check_warranty` (target, 3 underscores, tool).
- MCP endpoint = gateway URL **+ `/mcp`**. Without it: "Connection closed", which looks like a
  network problem.
- The Lambda gets the tool arguments directly in `event` (not `event["body"]`).
- A connector (`add gateway-connector --connector web-search`) needs no code, schema or key.
- The Gateway authorizer can't be changed in place: remove, recreate, re-add **all** targets.

## Identity (Lab 4)

- Runtime and Gateway both use `CUSTOM_JWT`: Cognito `discoveryUrl` + `allowedClients`.
- The Runtime forwards only allowlisted headers, so `Authorization` goes in `requestHeaderAllowlist`.
- The same user token travels client → Runtime → Gateway.
- **User id = `sub`.** Not email (access tokens have no email claim), not a header (anyone can set one).
- One agent per (session, `sub`), so one user never runs with another user's token.
- The CLI refusing to call without a token proves the config, **not** that AWS rejects it.
  To prove that, call the endpoint without a token (curl) and expect 401/403.

## Memory (Lab 2)

- Short-term: raw events in a session. Long-term: facts and summaries across sessions.
- Namespaces `/users/{actorId}/facts`, `/summaries/{actorId}/{sessionId}`; `actorId = sub`.
- SEMANTIC **infers facts the user never claimed** ("asked about PROD-003" became "owns PROD-003").
  Fix in the prompt: "never name a product the customer hasn't mentioned in this conversation".

## Cedar policies (Lab 7)

```cedar
permit(principal,
  action == AgentCore::Action::"ProcessRefund___process_refund",
  resource == AgentCore::Gateway::"<ARN>")
when { context.input.amount < 100 };

permit(principal, action == AgentCore::Action::"WarrantyCheck___check_warranty", resource == ...)
when { principal is AgentCore::OAuthUser };   // needed: default deny blocks every tool

forbid(principal, action == AgentCore::Action::"ProcessRefund___process_refund", resource == ...)
unless { context.input.reason like "*defective*" };
```

| Request | Result | Why |
|---|---|---|
| $45, "defective" | allowed | permit matches, no forbid |
| $45, other reason | denied | forbid beats permit |
| $500 | denied | no permit matches (default deny) |
| no amount | denied | can't evaluate → fail closed |

- ENFORCE blocks; LOG_ONLY only logs (use it first in production).
- The agent gets the same error for every deny. To find which rule decided, remove one and retest.
- Cedar can **deny** a call. It can't **rewrite** an argument. That's why agent-evals uses an
  interceptor that overwrites `userId` (ADR 0002): another user's order returns "not found".

## Evaluations (Lab 5)

- **Online:** samples live sessions (100% in the lab, 10-20% in production) and scores them with
  LLM judges: GoalSuccessRate, Correctness, ToolSelectionAccuracy, Conciseness.
- **On-demand:** score past traces. `--agent` needs the runtime **ID**; a wrong ID gives AccessDenied.
- **Levels:** TRACE (Correctness, Conciseness), SESSION (GoalSuccessRate), TOOL_CALL (ToolSelectionAccuracy).
- **Score bands:** 80-100 good, 60-80 review the low sessions, below 60 investigate.
- **Traps:**
  - Answers from Memory look like hallucinations to the judge. Fetch facts with a tool instead.
  - A correct "I don't know" scores 0. Use ground-truth `assertions`.
  - Judges are LLMs: scores move a few points between runs.
- **Ground truth:** `expectedResponse` for one turn, `assertions` for a session.

## Optimization (Lab 9, preview)

1. **Recommendation:** traces + one evaluator → a better system prompt or tool descriptions.
   Feed it failures, or it only writes down what already works.
2. **Config bundle:** a versioned, immutable prompt snapshot.
3. **A/B test:** the Gateway splits sessions 80/20, online eval scores both.
4. **Apply** only if p < 0.05 and the change is positive, and check every evaluator. There's no
   promote command; you deploy the winner yourself.

A recommendation is a hypothesis, not a fix.

## CLI flow

```bash
agentcore create / add runtime | memory | gateway | gateway-target | policy | online-eval
agentcore deploy          # "add" only edits agentcore.json; deploy makes it real (CDK)
agentcore dev | invoke | status --json | logs | traces
agentcore remove all --yes && agentcore deploy --yes   # cleanup
```

Async jobs (recommendations, A/B tests): "started" doesn't mean "worked". Poll the status.

## From the workshop to agent-evals

| Lab | Workshop (the CLI does it) | agent-evals (we build it) | Status |
|---|---|---|---|
| 4 | Cognito pool from a prereqs stack | Own pool in SAM, retained, `userId = sub` (ADR 0002) | Done (#1) |
| 3 | WarrantyCheck Lambda + schema | `get_order` Lambda + Orders table (`userId` + `orderId`) | Done (#3) |
| 1 | `agentcore create` + `deploy` | Strands agent, `MODEL_REGION=il-central-1`, IAM by hand | Now (#5) |
| 4 | `CUSTOM_JWT` on the Runtime | Only our Cognito JWTs; proven with curl and no token | Now (#5) |
| 3+4 | Gateway + JWT passthrough | Gateway + interceptor: `userId := sub`, raw JWT dropped | Next issue |
| 7 | Cedar deny at the Gateway | Interceptor overwrite; Cedar as an optional extra layer | Later |
| 5 | Online eval, built-in judges | Phase 2: our runner (Step Functions + Bedrock judge + SQS) | Phase 2 |
| 9 | Recommendation + A/B test | Phase 3: CI gate, the deploy fails if the score drops | Phase 3 |
| 2 | Memory | Not planned | - |

**Concepts carry over to a local agent** (Strands, MCP, Cedar, OpenTelemetry, LLM judges).
**Products don't** (Runtime, Memory service, Omni, Harness).
