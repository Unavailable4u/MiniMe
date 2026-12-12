"""
eo/run_settings.py -- PV-08 of the provider consolidation
(provider_consolidation_guide.md, sections 4.5 and 8, PV-08).

Which RUN MODE (fast / simple / auto / expert / beast) is this LLM call part
of? utils/llm_client.py needs the answer deep inside the provider chain, where
no mode is in scope and none is passed down, to turn a step's effort class into
a reasoning level (eo/model_catalog.py: EFFORT_TABLE). Entry points that DO
know the mode open a `scope(session_id, mode)`; llm_client calls
`mode_for(session_id)`.

The design is the one in eo/usage_context.py, for the same reason:

  1. FAST PATH, a context variable. Exact for the calling thread/task.
  2. FALLBACK, a binding by session id. contextvars do NOT cross into
     concurrent.futures.ThreadPoolExecutor workers, and most LLM calls fan out
     through such pools, but every llm_client call already carries a
     session_id, so a worker finds the run's mode by that id.

Bindings never leak: they end with the scope that made them (`scope()` always
unbinds, in a finally). If two LIVE scopes share one session id with
DIFFERENT modes, the later one wins and one warning is logged for that id.
(The same id and the same mode is normal, not a conflict: task_runner binds
first and execute_graph binds again inside it.)

A mode that is not one of the five (None, blank, a non-string, "turbo") is
"auto"; the check is case-insensitive.

This module imports nothing from the codebase (standard library only), so it
is safe to import from anywhere, utils/llm_client.py included.
"""
import contextlib
import contextvars
import functools
import inspect
import logging
import threading
from collections import Counter
from dataclasses import dataclass

_logger = logging.getLogger("eo.run_settings")

# Same five as eo/model_catalog.py RUN_MODES (a unit test pins that they agree);
# duplicated here because this module must import nothing from the codebase.
RUN_MODES = ("auto", "simple", "fast", "expert", "beast")
DEFAULT_MODE = "auto"


@dataclass(frozen=True)
class RunSettings:
    """What the calling thread's scope says: always a valid lowercase mode."""
    mode: str
    session_id: "str | None" = None


class _Entry:
    """One live scope. `session_ids` grows only through attach_session()."""
    __slots__ = ("mode", "session_ids")

    def __init__(self, mode: str):
        self.mode = mode
        self.session_ids: list = []


_current: "contextvars.ContextVar[tuple | None]" = contextvars.ContextVar(
    "run_settings_current", default=None)   # (RunSettings, _Entry) of this thread/task

_bindings: "dict[str, list[_Entry]]" = {}   # session_id -> live entries, oldest first
_lock = threading.Lock()                    # guards _bindings: read/written from many threads
_warned: set = set()
_MAX_WARNED = 1000


def normalize_mode(mode) -> str:
    """The run mode for any input: one of RUN_MODES, else "auto"."""
    if isinstance(mode, str):
        name = mode.strip().lower()
        if name in RUN_MODES:
            return name
    return DEFAULT_MODE


def _add(session_id: str, entry: _Entry) -> None:
    with _lock:
        live = _bindings.setdefault(session_id, [])
        if live and live[-1].mode != entry.mode and session_id not in _warned and len(_warned) < _MAX_WARNED:
            _warned.add(session_id)
            _logger.warning(
                "run_settings: session %r is bound to mode %r and %r at once; the later one wins (non-fatal).",
                session_id, live[-1].mode, entry.mode)
        live.append(entry)
        entry.session_ids.append(session_id)


def _drop(entry: _Entry) -> None:
    with _lock:
        for session_id in entry.session_ids:
            live = _bindings.get(session_id)
            if not live:
                continue
            try:
                live.remove(entry)
            except ValueError:
                pass
            if not live:
                _bindings.pop(session_id, None)
        entry.session_ids.clear()


def bind(session_id: str, mode) -> None:
    """Bind `session_id` to `mode` until unbind(session_id). Prefer scope(),
    which cannot forget to unbind. A falsy session id is ignored."""
    if session_id:
        _add(session_id, _Entry(normalize_mode(mode)))


def unbind(session_id: str) -> None:
    """Undo the latest bind(session_id). A no-op for an id that is not bound."""
    with _lock:
        live = _bindings.get(session_id)
        if not live:
            return
        entry = live.pop()
        if session_id in entry.session_ids:
            entry.session_ids.remove(session_id)
        if not live:
            _bindings.pop(session_id, None)


@contextlib.contextmanager
def scope(session_id: "str | None", mode):
    """Run every LLM call made inside this block, and every call on another
    thread that carries `session_id`, in run mode `mode`. Always unbinds.

    Must be entered and exited in the same context (same thread, or the same
    asyncio task), like any contextvar token."""
    entry = _Entry(normalize_mode(mode))
    settings = RunSettings(entry.mode, session_id or None)
    token = _current.set((settings, entry))
    if session_id:
        _add(session_id, entry)
    try:
        yield settings
    finally:
        _current.reset(token)
        _drop(entry)


def attach_session(session_id: "str | None") -> None:
    """Also bind a session id to the scope already open on this thread. For
    entry points that mint their own id after the scope opened (task_runner's
    `session_id or uuid4()`). A no-op without an open scope or without an id."""
    current = _current.get()
    if current is None or not session_id or session_id in current[1].session_ids:
        return
    _add(session_id, current[1])
    _current.set((RunSettings(current[1].mode, current[0].session_id or session_id), current[1]))


def current() -> "RunSettings | None":
    """The calling thread's own scope, or None. For code that is about to hand
    work to another thread; see carry()."""
    current_ = _current.get()
    return current_[0] if current_ is not None else None


def mode_for(session_id: "str | None" = None) -> str:
    """The run mode a call belongs to; "auto" when nothing is bound. Never
    raises. Order: this thread's scope, then the latest live binding of
    `session_id`, then "auto"."""
    current_ = _current.get()
    if current_ is not None:
        return current_[0].mode
    if session_id:
        with _lock:
            live = _bindings.get(session_id)
            if live:
                return live[-1].mode
    return DEFAULT_MODE


def carry(fn):
    """Wrap `fn` so that when it later runs on ANOTHER thread it runs inside
    the scope that is open right now on this one:

        executor.submit(run_settings.carry(worker), arg)

    For pool fan-out whose LLM calls carry no session id and so cannot be found
    by binding. With no scope open it returns `fn` untouched."""
    snap = current()
    if snap is None:
        return fn

    @functools.wraps(fn)
    def _wrapped(*args, **kwargs):
        with scope(snap.session_id, snap.mode):
            return fn(*args, **kwargs)
    return _wrapped


def applied(fn):
    """Decorator for entry points that take `mode` and `session_id`: runs the
    function inside scope(session_id, mode), both read from the call's own
    arguments. Adds nothing to the signature. Without a mode the run is "auto"."""
    sig = inspect.signature(fn)

    @functools.wraps(fn)
    def _wrapper(*args, **kwargs):
        try:
            bound = sig.bind_partial(*args, **kwargs).arguments
        except TypeError:
            bound = {}
        with scope(bound.get("session_id"), bound.get("mode")):
            return fn(*args, **kwargs)
    return _wrapper


# ---------------------------------------------------------------------------
# Counters: calls per (mode, level), in memory, for PV-16's balancer-stats
# route. Process-local and reset on restart, like the rest of the in-memory
# stats; a snapshot is a copy.
# ---------------------------------------------------------------------------

_counts: Counter = Counter()


def count_call(mode: str, level: str) -> None:
    with _lock:
        _counts[(mode, level)] += 1


def effort_counts() -> dict:
    """{"<mode>/<level>": calls} since the process started."""
    with _lock:
        return {f"{mode}/{level}": n for (mode, level), n in sorted(_counts.items())}


def reset_counts() -> None:
    with _lock:
        _counts.clear()
