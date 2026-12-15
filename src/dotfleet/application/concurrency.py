"""Bounded parallel execution with cooperative Ctrl-C cancellation."""

import collections.abc
import concurrent.futures

from dotfleet.adapters import cancellation

MAX_INSPECT_WORKERS = 8


def map_parallel[T, R](
    items: collections.abc.Sequence[T],
    fn: collections.abc.Callable[[T, cancellation.Cancellation], R],
    *,
    max_workers: int = MAX_INSPECT_WORKERS,
) -> tuple[R, ...]:
    """Run `fn(item, token)` in parallel and cancel promptly on KeyboardInterrupt."""
    if not items:
        return ()
    token = cancellation.Cancellation()
    if len(items) == 1:
        try:
            return (fn(items[0], token),)
        except KeyboardInterrupt:
            token.cancel()
            raise
    workers = min(max_workers, len(items))
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=workers)
    try:
        futures = [pool.submit(fn, item, token) for item in items]
        return tuple(future.result() for future in futures)
    except BaseException:
        token.cancel()
        raise
    finally:
        pool.shutdown(wait=True, cancel_futures=token.is_cancelled)
