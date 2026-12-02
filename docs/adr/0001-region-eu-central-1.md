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

## Consequences

- One `sam deploy`, one region in every config file and CI job.
- If a data-residency requirement appears later, the data layer (DynamoDB) moves back to
  il-central-1 and the tools pay the cross-region latency. Revisit this ADR then.
