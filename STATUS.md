# STATUS

_Updated 2026-12-08._

## Where it stands

- **Phase 1 (the agent): done**, deployed to `agent-evals-dev` (eu-central-1).
  A signed-in customer asks the agent about an order and gets their own order, only theirs.
- **Phase 2 (eval runner):** not started. Seed cases in `docs/eval-cases/first-failures.md`.
- **Track B current step (Gateway + Runtime with JWT): done**, including one Lambda tool
  (get_order + DynamoDB) behind the Gateway.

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
| 1. Bedrock adapter (`src/scratch_agent/bedrock_llm.py`), run locally | built, not yet run on real Bedrock |
| 2. The loop as a second agent on the Runtime | next |
| 3. Session memory in DynamoDB (the `Store` Protocol) | |
| 4. Traces to CloudWatch | |
| 5. The eval against both deployed agents | |

## Next

- Run step 1 on real Bedrock, then step 2.
