"""Thread-safe cooperative cancellation for read-only parallel operations."""

import threading


class CancelledError(RuntimeError):
    """Raised when a cooperative read-only operation is cancelled."""


class Cancellation:
    """Thread-safe cooperative cancellation token."""

    def __init__(self) -> None:
        self._event = threading.Event()

    @property
    def is_cancelled(self) -> bool:
        return self._event.is_set()

    def raise_if_cancelled(self) -> None:
        if self._event.is_set():
            raise CancelledError("operation cancelled")

    def cancel(self) -> None:
        self._event.set()
