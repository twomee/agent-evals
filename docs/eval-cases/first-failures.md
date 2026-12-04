# Failures seen by hand (seeds for the Phase 2 eval set)

Each one passed every test (status 200, valid JSON) and was still a wrong answer.
Phase 2 turns these into cases a judge model scores on every deploy.

## 1. Claims a lookup it never did (2026-12-04, Runtime, Nova 2 Lite, no tools)

- **Prompt:** "Where is my order 123?"
- **Answer (excerpt):** "After reviewing our records, I don't currently see an order with that
  number in our system ... Could you please provide: Your full name or account email ..."
- **Rules broken:**
  - It has no tools, so it reviewed nothing. It invented an action (system prompt: "Never invent
    order details").
  - It asks the customer to prove who they are. Identity comes only from the JWT `sub`, never
    from the conversation (ADR 0002): anyone can type someone else's email.
- **Not deterministic:** the same prompt on the laptop once answered correctly ("I don't have
  access to specific order details"). One run proves nothing; a case needs several runs.
