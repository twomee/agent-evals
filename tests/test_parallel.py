"""Asking several questions at the same time must not change what is asked or how it's reported."""

import threading

import pytest
from agent_from_scratch.shared.evals import Task

from evaluation import capability
from evaluation.client import Invocation
from evaluation.conversations import Conversation, Turn
from evaluation.parallel import run_in_parallel
from evaluation.run import main, run_all

QUIET = {"log": lambda message: None}
WAIT = 5  # seconds: only reached when the code under test is wrong


def ignore(done, result):
    pass


def test_as_many_jobs_as_workers_really_run_at_the_same_time():
    together = threading.Barrier(3, timeout=WAIT)  # breaks unless 3 jobs meet here
    assert len(run_in_parallel([together.wait] * 3, 3, ignore)) == 3


def test_never_more_than_the_workers():
    lock, running, most = threading.Lock(), [0], [0]
    pause = threading.Event()

    def job():
        with lock:
            running[0] += 1
            most[0] = max(most[0], running[0])
        pause.wait(0.01)
        with lock:
            running[0] -= 1

    run_in_parallel([job] * 12, 2, ignore)
    assert most[0] == 2


def test_results_keep_the_order_of_the_jobs_not_of_the_finish():
    second_done = threading.Event()

    def first():
        assert second_done.wait(WAIT)
        return "first"

    def second():
        second_done.set()
        return "second"

    finished = []
    results = run_in_parallel([first, second], 2, lambda done, r: finished.append((done, r)))
    assert results == ["first", "second"]
    assert finished == [(1, "second"), (2, "first")]


def test_a_bug_stops_the_eval_instead_of_paying_for_the_rest():
    asked = []

    def bug():
        raise KeyError("bug")

    def job():
        asked.append(1)
        threading.Event().wait(0.01)

    with pytest.raises(KeyError):
        run_in_parallel([bug] + [job] * 50, 1, ignore)
    assert len(asked) < 10


def test_every_answer_stays_with_its_own_agent_and_task():
    tasks = [Task(f"t{n}", f"question {n}") for n in range(6)]

    def call(arn, token, prompt, session_id):
        return Invocation(session_id, 200, f"{arn} {prompt}", 1.0)

    out = run_all(tasks, {"strands": "A", "scratch": "B"}, "t", 3, workers=4, call=call, **QUIET)

    arn = {"strands": "A", "scratch": "B"}
    assert len(out) == 36 and len({i.session_id for _, _, i in out}) == 36
    for agent, task_id, invocation in out:
        assert invocation.answer == f"{arn[agent]} question {task_id[1:]}"


def test_the_turns_of_a_conversation_wait_for_each_other():
    turns = [Turn(Task(f"q{n}", f"q{n}")) for n in range(3)]
    lock, open_sessions, asked = threading.Lock(), set(), {}

    def call(arn, token, prompt, session_id):
        with lock:
            assert session_id not in open_sessions, "two turns of one conversation at once"
            open_sessions.add(session_id)
            asked.setdefault(session_id, []).append(prompt)
        threading.Event().wait(0.002)
        with lock:
            open_sessions.remove(session_id)
        return Invocation(session_id, 200, "ok", 1.0)

    capability.ask_all(
        [Conversation("c", turns)], {"a": "A"}, "t", 8, workers=4, call=call, **QUIET
    )
    assert list(asked.values()) == [["q0", "q1", "q2"]] * 8


@pytest.mark.parametrize("workers", ["0", "-1", "many"])
def test_a_useless_number_of_workers_is_refused(workers, capsys):
    with pytest.raises(SystemExit):
        main(["--workers", workers])
    assert "--workers" in capsys.readouterr().err
