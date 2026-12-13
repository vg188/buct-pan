"""Bounded parallel work for independent byte ranges, with cooperative shutdown."""
from concurrent.futures import CancelledError, FIRST_COMPLETED, ThreadPoolExecutor, wait
from collections import deque
import threading

DEFAULT_WORKERS = 4
READ_WORKERS = 8
MAX_WORKERS = 128
PARALLEL_MIN_BYTES = 128 * 1024 * 1024
PARALLEL_UPLOAD_CHUNK_BYTES = 2 * 1024 * 1024
MEDIUM_UPLOAD_MIN_BYTES = 256 * 1024 * 1024
HUGE_UPLOAD_MIN_BYTES = 2 * 1024 * 1024 * 1024
MANY_READ_MIN_BYTES = 256 * 1024 * 1024


def select_workers(workers, size, *, direction="read"):
    if workers is None:
        if size < PARALLEL_MIN_BYTES:
            return 1
        if direction == "upload":
            if size >= HUGE_UPLOAD_MIN_BYTES:
                return 128
            if size >= MEDIUM_UPLOAD_MIN_BYTES:
                return 64
            return 16
        return READ_WORKERS if size >= MANY_READ_MIN_BYTES else DEFAULT_WORKERS
    if type(workers) is not int or not 1 <= workers <= MAX_WORKERS:
        raise ValueError(f"并发数必须是 1 到 {MAX_WORKERS} 的整数。")
    return workers


def byte_ranges(start, stop, size):
    while start < stop:
        count = min(size, stop - start)
        yield start, count
        start += count


def parallel_jobs(jobs, workers, execute, *, ordered=True, tick=lambda: None, expand=None):
    """Keep at most workers jobs outstanding; close unconsumed file results on exit.

    execute(job, check_stop) must check check_stop between requests or read blocks.
    The caller consumes file results inside a with block before advancing this iterator.
    No write is retried here; the protocol client owns all retry decisions.
    An unordered caller may expand a completed job into child jobs in the same pool.
    """
    if ordered and expand is not None:
        raise ValueError("Expanded jobs require unordered consumption.")
    stopped = threading.Event()

    def check_stop():
        if stopped.is_set():
            raise CancelledError()

    def run(job):
        check_stop()
        return execute(job, check_stop)

    jobs = iter(jobs)
    executor = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="buct-pan-range")
    pending, sequence, backlog = {}, deque(), deque()
    exhausted = False
    current = None

    def submit():
        nonlocal exhausted
        if backlog:
            job = backlog.popleft()
        elif not exhausted:
            try:
                job = next(jobs)
            except StopIteration:
                exhausted = True
                return False
        else:
            return False
        future = executor.submit(run, job)
        pending[future] = job
        sequence.append(future)
        return True

    try:
        for _ in range(workers):
            submit()
        while pending:
            tick()
            selected = (sequence[0],) if ordered else tuple(pending)
            ready, _ = wait(selected, timeout=0.1, return_when=FIRST_COMPLETED)
            if not ready:
                continue
            future = next(iter(ready))
            job = pending[future]
            # Retain a failed future until cleanup has drained the other workers.
            result = future.result()
            del pending[future]
            sequence.remove(future)
            current = result
            if expand is not None:
                backlog.extend(expand(job, result))
            while len(pending) < workers and submit():
                pass
            yield job, result
            if hasattr(result, "close"):
                result.close()
            current = None
    finally:
        stopped.set()
        for future in pending:
            future.cancel()
        executor.shutdown(wait=True, cancel_futures=True)
        if hasattr(current, "close"):
            current.close()
        for future in pending:
            if future.done() and not future.cancelled() and future.exception() is None:
                result = future.result()
                if hasattr(result, "close"):
                    result.close()
