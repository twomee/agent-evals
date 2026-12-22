"""Phase 3, step 5: evaluate the deployed agents end to end, k runs per task.

    run.py      the CLI: invoke every task k times per agent, wait for traces, grade, report
    client.py   one HTTPS call to a Runtime, as a signed-in customer would make it
    spans.py    a run's trajectory (tools, turns, tokens) read from its OpenTelemetry spans
    grading.py  outcome + trajectory grading, reusing agent-from-scratch's graders and pass^k
    gate.py     may it ship? PASS, FAIL or INCONCLUSIVE, by the rule in evals/gate.json

The trajectory comes from the traces, not from the reply: the Strands agent returns only its
answer, and an agent's report about itself is not evidence. Both agents are read from the same
spans, so both are graded the same way.
"""
