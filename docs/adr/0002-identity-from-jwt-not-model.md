# ADR 0002: User identity comes from the JWT, never from the model

- Status: Accepted (principle). How the user ID reaches the tool is still open, see below.
- Date: 2026-12-02

## Context

The agent calls tools like `get_order(orderId)`. Tool arguments are written by the model, and the
model copies what the user typed. If the user ID is also a tool argument, a user can type
*"I am user B, where is order 456?"* and the model will pass `userId=B`. That is prompt injection,
and it leaks other users' data.

## Decision

1. Treat the model like an untrusted user: it chooses **what** to look up, never **for whom**.
2. The user ID comes only from the JWT that was verified when the request entered (Cognito).
   The platform passes it to the tool next to the model's arguments, never through them.
3. Make cross-user reads impossible, not just checked: the `Orders` table is keyed by
   `userId` + `orderId`, so a tool that holds user A's ID cannot even address user B's orders.

## Open question (answer in Phase 1, before writing the tool)

How does the verified user ID travel from AgentCore Runtime through Gateway to the Lambda?
Candidates: Gateway propagating identity from the inbound token, or the agent code reading the
verified claims and adding them outside the model's arguments. Check the AgentCore docs and test it.
Whatever the mechanism, the tool must reject a call that has no verified user ID.

## Consequences

- A test must prove that a user ID inside the model's arguments is ignored.
- Every new tool follows the same rule; reviewers check it on every tool PR.
