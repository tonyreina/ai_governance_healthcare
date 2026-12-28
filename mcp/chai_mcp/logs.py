"""Logging: what is written, and what is deliberately not (M2).

A client controls the text of its request, and every library that handles it may log
what it received: a validation error quotes the input, a traceback quotes a frame, a
method name or a tool name arrives in a message. So this service does not trust any
logger but its own:

* Only the ``chai.mcp`` loggers may carry text of their own, and they log a method,
  a path (cut short) and a status, an exception CLASS, and fixed words.
* Every other logger (the SDK, uvicorn, pydantic, asyncio, httpx) is at WARNING, and
  a record from one is reduced to its logger, its level and the class of its exception.
  Its message, its arguments and its traceback are never written.
* Every line is one JSON object, so a newline or a control character in a value cannot
  start a line of its own, and no record is longer than ``MAX_RECORD``.
* A burst is bounded: past ``BURST`` records, only ``RATE`` a second are written, and
  the number dropped is said once the burst is over: on the next record written, or
  on its own line after ``QUIET_SECONDS`` with nothing written, or at shutdown.
"""

from __future__ import annotations

import json
import logging
import sys
import threading
import time
from collections.abc import Callable

# Libraries that log a request's URL or headers. At WARNING, and reduced besides.
QUIET = ("httpx", "httpcore", "httpx2", "httpcore2", "hpack")
OWN = "chai.mcp"
MAX_RECORD = 300
MAX_FIELD = 120
BURST = 50
RATE = 10.0
# After a drop, how long with nothing written before the count is said on its own.
QUIET_SECONDS = 1.0


def quiet_libraries() -> None:
    for name in QUIET:
        logging.getLogger(name).setLevel(logging.WARNING)


def _own(name: str) -> bool:
    return name == OWN or name.startswith(OWN + ".")


class Reduce(logging.Filter):
    """Reduce a record from a logger that is not ours to what is safe to say of it."""

    def filter(self, record: logging.LogRecord) -> bool:
        text = record.getMessage() if _own(record.name) else "(details withheld)"
        error = record.exc_info[0].__name__ if record.exc_info else None
        record.msg, record.args = text, None
        record.exc_info = record.exc_text = None
        record.stack_info = None
        record.error_class = error  # type: ignore[attr-defined]
        return True


class Bound(logging.Filter):
    """A token bucket: a burst, then a steady rate, and a note of what was lost.

    The note rides on the next record that is written. A flood that ends in silence
    has no next record, so ``report`` is also called with the count once ``quiet``
    seconds pass after a drop with nothing written since, and by ``flush`` (at
    shutdown, see ``flush_dropped``). That is at most one line more every ``quiet``
    seconds.
    """

    def __init__(
        self,
        burst: int = BURST,
        rate: float = RATE,
        report: Callable[[int], None] | None = None,
        quiet: float = QUIET_SECONDS,
    ) -> None:
        super().__init__()
        self._burst, self._rate = float(burst), rate
        self._tokens = float(burst)
        self._at = time.monotonic()
        self._dropped = 0
        self._report, self._quiet = report, quiet
        self._timer: threading.Timer | None = None
        self._lock = threading.Lock()

    def filter(self, record: logging.LogRecord) -> bool:
        with self._lock:
            now = time.monotonic()
            self._tokens = min(
                self._burst, self._tokens + (now - self._at) * self._rate
            )
            self._at = now
            if self._tokens < 1:
                self._dropped += 1
                self._schedule()
                return False
            self._tokens -= 1
            if self._dropped:
                record.msg = f"{record.msg} [{self._dropped} records dropped]"
                self._dropped = 0
            return True

    def _schedule(self) -> None:
        if self._report is None or self._timer is not None:
            return
        self._timer = threading.Timer(self._quiet, self.flush)
        self._timer.daemon = True
        self._timer.start()

    def flush(self) -> None:
        """Say how many records were dropped and not yet said, if any."""
        with self._lock:
            self._timer = None
            dropped, self._dropped = self._dropped, 0
        if dropped and self._report is not None:
            self._report(dropped)


# The installed handler's bucket, so shutdown can say what it dropped and never said.
# Not the handler's close: uvicorn re-raises SIGTERM once it has shut down, so the
# process ends before atexit and logging.shutdown run. The app's lifespan shutdown is
# what a stopping container still passes through (chai_mcp.asgi).
_installed: Bound | None = None


def flush_dropped() -> None:
    """Say how many records the installed handler dropped and has not yet said."""
    if _installed is not None:
        _installed.flush()


class OneLine(logging.Formatter):
    """One JSON object per record, bounded, with no traceback."""

    def format(self, record: logging.LogRecord) -> str:
        entry = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(record.created)),
            "level": record.levelname,
            "logger": record.name[:MAX_FIELD],
            "msg": record.getMessage()[: MAX_FIELD * 2],
        }
        error = getattr(record, "error_class", None)
        if error:
            entry["error"] = str(error)[:MAX_FIELD]
        line = json.dumps(entry, ensure_ascii=True)
        if len(line) > MAX_RECORD:
            entry["msg"] = entry["msg"][: max(0, MAX_RECORD - 120)]
            line = json.dumps(entry, ensure_ascii=True)
        return line[:MAX_RECORD]


def configure_logging(stream=None) -> logging.Handler:
    """Install the one handler, and put every logger but ours at WARNING."""
    global _installed
    handler = logging.StreamHandler(stream or sys.stderr)
    handler.setFormatter(OneLine())

    def report(dropped: int) -> None:
        # Written past the filters, which would count it as one more drop: the
        # words are fixed and the number is ours, so there is nothing to reduce.
        record = logging.LogRecord(
            OWN, logging.WARNING, __file__, 0, "%d records dropped", (dropped,), None
        )
        with handler.lock:
            handler.emit(record)

    _installed = Bound(report=report)
    handler.addFilter(Reduce())
    handler.addFilter(_installed)
    root = logging.getLogger()
    for old in list(root.handlers):
        root.removeHandler(old)
    root.addHandler(handler)
    root.setLevel(logging.WARNING)
    logging.getLogger(OWN).setLevel(logging.INFO)
    logging.getLogger("chai.mcp.access").setLevel(logging.INFO)
    quiet_libraries()
    return handler
