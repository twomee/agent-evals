# DECISIONS

One line per decision: **since** X, **I chose** Y, **the cost is** Z.

| # | Date | Decision |
|---|---|---|
| 1 | 2026-12-02 | **Since** the model can be talked into anything, **I chose** to take the user ID only from the verified JWT `sub`, never from the conversation (ADR 0002). **Cost:** identity has to travel through the platform (header allowlist, interceptor) instead of a simple tool argument. |
| 2 | 2026-12-03 | **Since** Claude is blocked for this account in il-central-1, **I chose** Amazon Nova 2 Lite via a `global.` profile, as a config value (ADR 0001 amendment). **Cost:** requests may be served in any region; a weaker model than planned. |
| 3 | 2026-12-04 | **Since** the agent must call tools as the customer, **I chose** the customer's own token for tools, not an agent identity. **Cost:** a run can fail if the token expires mid-run (60 min lifetime vs runs of seconds; the client refreshes and retries). |
| 4 | 2026-12-04 | **Since** a field the model can't see is a field it can't be talked into filling, **I chose** tool schemas without `userId`. **Cost:** none in code; but the schema is only documentation, so it does not replace the interceptor (see 6). |
| 5 | 2026-12-04 | **Since** the AWS docs don't promise the Gateway checks the token before the interceptor runs, **I chose** to verify the signature again in the interceptor. **Cost:** PyJWT + cryptography in the interceptor Lambda, about 1 ms per tool call. Observed later: the Gateway does reject a missing token first, so this is defense in depth. |
| 6 | 2026-12-04 | **Since** a Gateway without its interceptor was an IDOR (any signed-in user could pass another user's ID; proven on dev), **I chose** to ship the Gateway and interceptor in one change, enforced by a test. **Cost:** bigger PRs for anything touching the Gateway. |
| 7 | 2026-12-04 | **Since** the interceptor sits where every tool call passes, **I chose** to set `userId := sub` there for all tools, not in each tool. **Cost:** one more Lambda on every tool call (latency, a failure point). |
| 8 | 2026-12-04 | **Since** every library in a Lambda is attack surface and CVE noise, **I chose** a separate build per Lambda with only what it imports (src/Makefile). **Cost:** a Makefile and pinned requirements to keep in sync (a test checks it). get_order went from all of src/ to 32 KB. |
| 9 | 2026-12-04 | **Since** each request carries a different customer's token and conversation, **I chose** one agent per request, closed after it. **Cost:** an MCP handshake + tools/list on every request (a few hundred ms); a shared agent would leak tokens and history between customers. |
| 10 | 2026-12-04 | **Since** the built-in JWT check covers signature, issuer, expiry and client, **I chose** the managed check over a Lambda authorizer. I'd use a Lambda authorizer only for checks it can't do (e.g. "is this user blocked in our DB"). **Cost of a Lambda authorizer:** latency on every request, and every bug in custom auth code is a security hole. |
