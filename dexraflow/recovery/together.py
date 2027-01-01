"""Reading faster without looking less.

Nearly all the time of a recovery is waiting for answers. So the questions of one look at one lead are sent at the same
time, and none is sent twice within that look. Everything else stays as it was: there is one lead at a time, every look asks
anew, nothing is kept for the next one, and the look before a write and the one after it stay two looks.

A service whose adapter knows nothing of this is asked one question after the other, as before.
"""
from __future__ import annotations

import threading
import time
from contextvars import copy_context
from typing import Any, Callable

from .. import http

SLOWED = 60.0               # seconds: for so long after a service said "too many requests", one question at a time


class _Answer:
    def __init__(self) -> None:
        self.there, self.value, self.error = threading.Event(), None, None      # type: threading.Event, Any, BaseException | None


class Look:
    """The answers of one look. Whoever asks first sends the question, and whoever asks the same waits for that answer."""

    def __init__(self) -> None:
        self._lock, self._answers = threading.Lock(), {}         # type: threading.Lock, dict[str, _Answer]
        self.fields: list[str] = []                              # what this look reads of the contact

    def once(self, question: str, ask: Callable[[], Any]) -> Any:
        with self._lock:
            a, mine = self._answers.get(question), False
            if a is None:
                a, mine = self._answers.setdefault(question, _Answer()), True
        if mine:
            try:
                a.value = ask()
            except BaseException as e:
                a.error = e
            finally:
                a.there.set()
        a.there.wait()
        if a.error is not None:
            raise a.error
        return a.value


class Asked:
    """What an adapter needs for it: `_once` around every read, and `questions` to say what a look will ask."""
    look: Look | None = None

    def _once(self, question: str, ask: Callable[[], Any]) -> Any:
        return self.look.once(question, ask) if self.look else ask()

    def prepare(self) -> bool:
        """Ask now for what a write would need to know, such as whose account the key is for: between the last look and a write nothing
        may be asked. True when something was asked, so that what was seen before may be old. An adapter whose writes need nothing leaves it."""
        return False


def slowed() -> bool:
    return http.limited_at is not None and time.monotonic() - http.limited_at < SLOWED


def at_once(questions: list[Callable[[], Any]]) -> None:
    """Send them all, and wait for the last answer. What went wrong is told to whoever uses the answer: nobody may need it."""
    if len(questions) < 2 or slowed():
        return in_turn(questions)
    stopped: list[BaseException] = []

    def ask(question: Callable[[], Any]) -> None:
        try:
            question()
        except Exception:       # noqa: BLE001  kept in the look
            pass
        except BaseException as e:
            stopped.append(e)
    # Not a pool: its threads would keep the program alive after Ctrl-C, until the last answer.
    threads = []
    for q in questions:
        t = threading.Thread(target=copy_context().run, args=(ask, q), daemon=True, name="dexraflow-read")
        try:
            t.start()
        except RuntimeError:                    # the computer allows no more threads. What was not asked is asked when it is needed
            break
        threads.append(t)
    for t in threads:
        t.join()
    if stopped:
        raise stopped[0]


def in_turn(questions: list[Callable[[], Any]]) -> None:
    for question in questions:
        try:
            question()
        except Exception:       # noqa: BLE001  kept in the look
            pass
