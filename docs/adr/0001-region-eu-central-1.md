# ADR 0001: Run everything in eu-central-1 (Frankfurt)

- Status: Accepted
- Date: 2026-12-02

## Context

The default region for my AWS work is il-central-1 (Israel). The agent needs Amazon Bedrock
AgentCore. On 2026-12-02, `bedrock-agentcore-control list-agent-runtimes` returned
`AccessDeniedException` in il-central-1 for an admin user and worked in eu-central-1, so AgentCore
is not usable in il-central-1 from this account.

Bedrock models (Claude, Amazon Nova) are listed in both regions.

## Options considered

| Option | Pros | Cons |
|---|---|---|
| Split: agent in eu-central-1, data and tools in il-central-1 | Data stays in Israel | Every tool call crosses regions (latency, transfer cost); two stacks; cross-region ARNs in IAM and config |
| **Everything in eu-central-1** | One region, one stack, simple IAM, no cross-region hops | Further from users in Israel (~50 ms more per request) |
| Wait for AgentCore in il-central-1 | Ideal location | No date; blocks the project |

## Decision

Run everything in eu-central-1. Nothing requires the data to stay in Israel: no law, no customer.

## Amendment (2026-12-02): model calls go to il-central-1

After account verification, the Bedrock playground in eu-central-1 returned
`429 Too many tokens per day`. Service Quotas showed **0 tokens per day for every model** in
eu-central-1 for this account, and the per-day quotas are not adjustable from the console.
il-central-1 has millions of tokens per day, and a Nova Lite call there worked.

Decision: everything stays in eu-central-1 **except the model calls (arrow 3)**, which go to
il-central-1. The agent reads the model region from config (`MODEL_REGION`), never hardcoded.

Why this split is fine when the first one was rejected: the rejected split put *every tool
call and every read* across the border. This one moves only the model call, which takes
1-5 seconds anyway, so ~50 ms more is noise. Switching back is one config value once AWS
raises the eu-central-1 quota.

## Consequences

- One `sam deploy`, one region in every config file and CI job.
- If a data-residency requirement appears later, the data layer (DynamoDB) moves back to
  il-central-1 and the tools pay the cross-region latency. Revisit this ADR then.

## Amendment (2026-12-03): the model is Amazon Nova 2 Lite, for now

Claude models (`global.anthropic.claude-haiku-5-5`, `global.anthropic.claude-sonnet-5-5`) return
`AccessDeniedException: ... is not available for this account` in il-central-1. Amazon Nova 2 Lite
(`global.amazon.nova-2-lite-v1:0`) works.

Decision: the agent uses Nova 2 Lite. The model is config (`MODEL_ID`), like the region, so
moving to Claude once the account gets access is one value, with no code change.

Note: a `global.` inference profile lets Bedrock run the request in any region it chooses. Fine
here (no data-residency rule, see above). If one appears, use a geographic profile (`eu.`) instead.
