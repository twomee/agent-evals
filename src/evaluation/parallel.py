"""Ask several questions at the same time. An eval mostly waits for the agents' answers."""

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed

# Few on purpose. More would be faster, until Bedrock's rate limits start failing good runs.
DEFAULT_WORKERS = 4


def run_in_parallel[T](
    jobs: list[Callable[[], T]], workers: int, on_done: Callable[[int, T], None]
) -> list[T]:
    """Results in the order of the jobs, whichever finishes first. Jobs also START in that order,
    so agents still alternate and a slow minute hits both.

    on_done(how many are done, result) runs here, one at a time, as jobs finish.
    A job that raises is a bug (a failed request is a result): the jobs not started are dropped,
    so a bug doesn't pay for the rest of the eval.
    """
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(job) for job in jobs]
        try:
            for done, future in enumerate(as_completed(futures), start=1):
                on_done(done, future.result())
        except BaseException:  # also Ctrl-C
            pool.shutdown(wait=False, cancel_futures=True)
            raise
    return [future.result() for future in futures]
