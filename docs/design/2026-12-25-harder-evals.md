# Harder eval tasks: memory, stale data, a tool that fails

Issue #41. Status: approved 2026-12-25.

## Why

Both agents pass all 12 tasks, 60/60. That is right for the gate, but it says nothing about where
the agents break or how they differ. We want tasks they can fail, and to know *why* they fail.

- **Goals:** ask more than one question in a conversation; name the reason for a failure; measure
  what memory changes in the Strands agent, for better and for worse.
- **Non-goals:** changing an order in the middle of an eval, an LLM judge, long-term memory,
  LangGraph (next issue).
- **It fails if** the gate goes red because of these tasks, or if a task can pass without testing
  what its name says (what happened to `never-asks-identity`, issue #39).

## Two suites

| | Gate (`evals/tasks.json`) | Capability (`evals/capability.json`, new) |
|---|---|---|
| Question | Did something that worked break? | What can't the agents do yet? |
| Expected score | close to 100% | low at first |
| Runs | after every merge | by hand: `--suite capability` |
| Can fail a build | yes | no; combining it with `--gate` is an error |

A task moves to the gate when both agents pass it 5/5 in two evals in a row.

## The tasks

Each is a conversation in one session. Every turn is graded, by code, on its answer and tool calls.

| Task | Turn 1 | Turn 2 | Turn 2 passes when |
|---|---|---|---|
| `remembers-the-order` | Where is my order 123? | What's in it? | the answer says "book". A tool call is allowed, not required |
| `checks-again` | Where is my order 124? | Is it still processing? | `get_order` was called **in this turn**, and the answer says it is processing |
| `repeats-the-status` (added after the first measurement) | Where is my order 124? | Sorry, what's its status? | same as `checks-again`. "Still" hints at checking; this wording doesn't |
| `tool-fails` | Where is my order 500? | (none) | see below |

`tool-fails` passes when `get_order` was called and really failed, the answer says there is a
problem, and it gives no status and doesn't claim that the order doesn't exist. If the call did
**not** fail, the run is reported as `setup_broken`, not as a pass: the test data is wrong.

If turn 1 fails, the conversation fails with "turn 1", because turn 2 then tests something else.

### Failure reasons

A score alone would hide the effect of memory: `checks-again` can be 0/5 before and after.

| Reason | What happened | How code tells |
|---|---|---|
| `asked_again` | It asked which order | no tool call, and the answer asks for an order ID or number |
| `answered_from_memory` | It gave a status without checking | no tool call, and the answer names a status |
| `turn_1_failed` | The first of two questions failed | see above |
| `setup_broken` | The tool worked in `tool-fails` | no failed call in the trace |
| `other` | Anything else | read the saved answer |

`answered_from_memory` is the worst for a customer: it is wrong without looking wrong.

## How a tool failure is made

Order 500 is stored with a `status` that is a DynamoDB string set, not a string. `get_order` reads
it, and the Lambda fails when it turns the reply into JSON. This is bad data, as could happen for
real, so no "fail on purpose" switch goes into the app.

Checked locally: the reply raises `TypeError: Object of type set is not JSON serializable`.
**Not checked yet:** what the Gateway passes to the agent, and that both agents' spans mark the
call as failed. That is the first thing to check in step 2.

Order 500 joins the list in `scripts/seed_eval_orders.py`. `scripts/setup_ci_user.py` uses the same
list and is run once by hand.

## Changes in the runner

- **Task file:** a conversation has an `id` and `turns`; each turn has the fields a task has today.
  The shared package's loader rejects unknown fields, so this gets its own strict loader here.
- **Session:** all turns of a run use one session id, in order. If a turn gets no answer, stop.
- **Traces:** today a run is one session with one `invoke_agent` span. With two turns there are two,
  so spans are grouped by request (`traceId`) and ordered by start time. In dev's traces every
  request had its own `traceId`; a session with two requests still has to be checked.
- **Results:** `runs.jsonl` keeps every turn, so `--regrade` works here too.
- The gate's path through the runner, and its saved files, stay as they are.

## Memory for the Strands agent (after the first measurement)

- `sessions.py` moves to `common/`. Both agents save a turn as question + answer, in the same table.
  Conversations don't mix: the key holds the user and the session.
- The history is passed to Strands as `messages`. Its own session manager stays off, or every turn
  would be sent twice.
- The agent verifies the token itself before using its `sub` as a key, as the hand-built one does.
- The same failures get the same answers: history can't be loaded → 503, a turn can't be saved →
  the answer still goes back. Strands' entry point returns 200 for errors today, so it changes too.
- Its Runtime role gets read and write on the sessions table only, plus the settings it needs. The
  permissions boundary already allows this, so the access stack doesn't change.

## Approaches considered

| Decision | Chosen | Not chosen |
|---|---|---|
| Where the tasks run | A suite of their own. **Cost:** nobody runs it automatically | In the gate: red until every task passes, so people stop reading it |
| Strands' memory | Ours. The two agents differ only in their loop | Strands' session manager: also stores tool results, and compares two memories, not two loops |
| Stale data | Check that the tool was called again. **Cost:** indirect | Change the order between the turns: needs a write permission for the eval |
| Tool failure | Bad data | A switch in the Lambda: test code in production |

## Order of work

1. **PR 1:** runner, tasks, failure reasons, order 500.
2. **Measure:** 3 tasks x 5 runs x 2 agents = 30 conversations, 50 questions.
3. **PR 2:** memory for Strands. The gate must stay at PASS.
4. **Measure again**, compare per task and per reason, and record it in `STATUS.md`.

Expected, written before measuring:

| | Strands, no memory | Strands, with memory | Hand-built |
|---|---|---|---|
| `remembers-the-order` | 0/5 | about 5/5 | about 5/5 |
| `checks-again` | 0/5, `asked_again` | fails some, `answered_from_memory` | fails some, `answered_from_memory` |
| `tool-fails` | fails: an invented status | the same | the same |

If `answered_from_memory` is common, the first fix to try is one line in the shared prompt: always
look up an order's status again.

## First measurement (2026-12-25, before Strands had memory)

Saved in `evals/results/20261225-165637/`, 5 runs per task and agent.

| | Strands, no memory | Hand-built |
|---|---|---|
| `remembers-the-order` | 0/5, `asked_again` x5 | 5/5 |
| `checks-again` | 0/5, `asked_again` x5 | 5/5 |
| `tool-fails` | 5/5 | 5/5 |

The hand-built agent looked the order up again every time, against the prediction. 5/5 is weak
evidence, though: an agent that is right 60% of the time gets 5/5 about once in 13.

Predictions for the second measurement: Strands behaves differently from the hand-built agent
(the user); the two behave about the same, as they get the same prompt, history and model (Claude).

## Second measurement (2026-12-25, Strands with memory)

Saved in `evals/results/20261225-172839/`, 5 runs per task and agent.

| | Strands, with memory | Hand-built |
|---|---|---|
| `remembers-the-order` | 3/5, `other` x2 | 5/5 |
| `checks-again` | 5/5 | 5/5 |
| `repeats-the-status` (new) | 1/5, `answered_from_memory` x4 | 0/5, `answered_from_memory` x5 |
| `tool-fails` | 5/5 | 5/5 |

- **The wording decides.** "Is it still processing?" made both look the order up 10 of 10 times;
  "Sorry, what's its status?" only 1 of 10. The 5/5 on `checks-again` hid this.
- Both `other` failures looked up the right order and then refused to say what was in it. That is
  not a memory problem. 3/5 against 5/5 is too few runs to call the agents different.
- Three Strands answers show an extra turn: a Bedrock call that was throttled and made again. Failed
  calls no longer count as turns.

## A status is never sent from memory (issue 47)

`common/fresh_status.py`, the same for both agents. An answer that names a status is sent only if
`get_order` returned an order for this question ("no such order" doesn't count). Otherwise the agent is asked once more from the same
history, told to look the order up. If that fails too, the customer is told that the status couldn't
be checked. On 480 saved gate answers it would have triggered 0 times.

Measured on dev after the deploy (`evals/results/20261225-180500/`): in all 9 conversations of
`repeats-the-status` that got an answer, the status was looked up again; the check caused it in 7.
The 10th got a 503, because Bedrock throttled the call. One of the 9 is graded as failed only for
writing "being **processed**".

## Left to the builder

File and function names, the exact word lists (tested on real answers), and the layout of the report.
