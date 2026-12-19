"""
utils/key_balancer.py -- PV-07 of the provider consolidation
(provider_consolidation_guide.md, PD-13 and 4.2 / 4.6): the key balancer, the
rate-limit manager that owns every rate limit.

NEW MODULE, NOT WIRED YET. Nothing outside its own unit test imports it.
PV-13 (code-agent adapters) and PV-14 (the retry engine in utils/llm_client.py)
call it; PV-15 retires the machinery it replaces. Until then production
behaviour is unchanged. It imports the catalog (eo.model_catalog) and the
standard library only, never utils.llm_client.

Public API (module level, one balancer per process):

    lease = acquire(pool, est_tokens, *, preferred=None, session_id=None, max_wait_s=4.0)
    release(lease, *, actual_tokens=None, outcome="ok", retry_after_s=None)
    is_blocked(key_env) -> bool
    snapshot() -> dict
    set_waiter(fn)           # PV-14 installs the interruptible wait, see below

    PoolBusy(wait_hint_s)    raised when no key frees up within max_wait_s;
                             the caller moves to the NEXT STEP, it does not
                             retry the same pool
    PoolHasNoKeys            a PoolBusy: the pool has no configured key; the
                             caller skips the step with one warning
    outcome: ok | rate_limited | server_error | timeout | auth | billing | cancelled

Tokens. `est_tokens` and `actual_tokens` are an int (counted as input tokens)
or an (input_tokens, output_tokens) pair. tpm is checked on input + output,
itpm on input, otpm on output, so Anthropic's two limits need the pair. Pass
the tokens the provider COUNTS toward its limit: Groq and Anthropic do not
count cached input.

Per key (one key = one organisation or project; state is kept per pool and
key, because Groq limits are per model and the dev key serves both Groq
pools):
  * in-flight calls and an adaptive concurrency limit, starting at the pool's
    initial_concurrency, halved (minimum 1) on every 429, raised by 1 after
    20 quiet seconds (no 429, no earlier raise) on an `ok`, up to
    max_concurrency;
  * a 60 s sliding window of requests, input tokens and output tokens, and a
    24 h request count (rpd, in one-minute buckets);
  * `blocked_until` (a 429: now + clamp(Retry-After, 1, 20 s)) and
    `unhealthy_until` (auth or billing failure: 5 minutes);
  * a pacing bucket: sustained target_fraction * rpm / 60 dispatches a second,
    bursts up to 10% of rpm (Anthropic enforces limits over short intervals).
    No known rpm, no pacing.

acquire() picks the best key. A key is FREE when it is healthy, not blocked,
under its concurrency limit, has a pacing token, and adding this call keeps
every window under target_fraction x process share of the pool's limits (a
null limit is ignored). Among free keys the lowest load score wins:
max(in_flight / concurrency_limit, window use / limit for each limit);
`preferred` (a hint, never a pin) wins when it is free and its score is
within 0.15 of the best. The estimate is charged at once and replaced by the
actual tokens in release(). If every key of the pool is unhealthy, the least
recently failed one is handed out anyway (a run never fails without a real
call). A request that is larger than a whole budget can never fit, so it
raises PoolBusy at once instead of waiting.

If no key is free it waits in slices of at most 0.25 s, at most `max_wait_s`
in total (callers pass LLM_ACQUIRE_WAIT_S, or LLM_ACQUIRE_WAIT_LAST_S for the
last step), then raises PoolBusy.

Waiting goes through ONE function, `waiter(seconds, session_id)`, which must
sleep and must raise to abort. The default is time.sleep. PV-14 installs the
real one with set_waiter(): run_guard.raise_if_stopped(session_id) (RunStopped)
followed by llm_client._interruptible_sleep(seconds, session_id) (
ShutdownRequested, PauseRequestedMidRetry), so request_shutdown() and a run
cancel end a wait at once. It is injected, not imported, because this module
must not import llm_client (llm_client imports this module).

Knobs (environment, read when the balancer is built; a bad value falls back
to the default with one warning): LLM_TARGET_FRACTION (0.7; the JSON file's
"target_fraction" is the default when the variable is unset), LLM_ACQUIRE_WAIT_S
(4), LLM_ACQUIRE_WAIT_LAST_S (20), LLM_RETRY_AFTER_MAX_S (8),
LLM_PROCESS_SHARE (1.0; with N containers set 1/N: it scales every limit and
the concurrency bounds). The two wait settings and the Retry-After maximum are
policies of the CALLER (4.2); the balancer only exposes them in settings and
snapshot()["settings"].

Limits come from backend/config/provider_limits.json ("pools", or "dev" when
MINIME_USE_DEV_KEYS=1). Keys come from model_catalog.pool_keys(pool) and are
re-read every KEYS_REFRESH_S seconds, so setting PROD_GROQ_120B_KEY_2 adds
capacity with no code change. Only key NAMES are handled, logged or reported,
never a value. Thread-safe: one lock per pool. No network, Redis or database.
"""
from __future__ import annotations

import collections
import dataclasses
import json
import logging
import math
import os
import pathlib
import threading
import time

from eo import model_catalog

_logger = logging.getLogger("utils.key_balancer")

CONFIG_PATH = pathlib.Path(__file__).resolve().parent.parent / "config" / "provider_limits.json"

OUTCOMES = ("ok", "rate_limited", "server_error", "timeout", "auth", "billing", "cancelled")
LIMIT_FIELDS = ("rpm", "tpm", "rpd", "itpm", "otpm")

WINDOW_S = 60.0
DAY_MINUTES = 1440
WAIT_SLICE_S = 0.25
KEYS_REFRESH_S = 5.0
QUIET_S = 20.0               # quiet time before concurrency grows by one
UNHEALTHY_S = 300.0          # after an auth or billing failure
BLOCK_MIN_S = 1.0            # a 429 blocks the key for clamp(Retry-After, 1, 20)
BLOCK_MAX_S = 20.0
DEFAULT_RETRY_AFTER_S = 5.0  # a 429 that carried no usable Retry-After
PREFERRED_MARGIN = 0.15
BURST_FRACTION = 0.10
# A pool missing from the JSON file starts small and learns from 429s.
FALLBACK_INITIAL_CONCURRENCY = 1
FALLBACK_MAX_CONCURRENCY = 4


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------

class PoolBusy(Exception):
    """No key of the pool freed up within the wait budget (or the request can
    never fit). The caller goes to the next step. `wait_hint_s` is a rough
    estimate of when a key could free up, or None when it never will for this
    request; `reason` is "busy", "too_large" or "no_keys"."""

    def __init__(self, pool, wait_hint_s=None, reason="busy"):
        hint = "unknown" if wait_hint_s is None else f"~{wait_hint_s:.1f}s"
        super().__init__(f"pool {pool!r} {reason}; next key free in {hint}")
        self.pool = pool
        self.wait_hint_s = wait_hint_s
        self.reason = reason


class PoolHasNoKeys(PoolBusy):
    """The pool has no configured key. PV-14 skips the step with one warning."""

    def __init__(self, pool):
        super().__init__(pool, None, "no_keys")


# ---------------------------------------------------------------------------
# Settings and limits file
# ---------------------------------------------------------------------------

@dataclasses.dataclass(frozen=True)
class Settings:
    target_fraction: float = 0.7
    process_share: float = 1.0
    acquire_wait_s: float = 4.0
    acquire_wait_last_s: float = 20.0
    retry_after_max_s: float = 8.0


_SETTINGS_ENV = {
    "target_fraction": ("LLM_TARGET_FRACTION", "fraction"),
    "process_share": ("LLM_PROCESS_SHARE", "fraction"),
    "acquire_wait_s": ("LLM_ACQUIRE_WAIT_S", "seconds"),
    "acquire_wait_last_s": ("LLM_ACQUIRE_WAIT_LAST_S", "seconds"),
    "retry_after_max_s": ("LLM_RETRY_AFTER_MAX_S", "seconds"),
}
_MAX_SETTING_S = 3600.0


def load_settings(environ=None, target_fraction_default=None) -> Settings:
    """Read the five tuning variables. Unset or blank -> the default (for the
    target fraction: `target_fraction_default`, the limits file's value, when
    given); an invalid value -> the default with one warning. Never raises."""
    env = os.environ if environ is None else environ
    defaults = Settings()
    if target_fraction_default is not None:
        defaults = dataclasses.replace(defaults, target_fraction=target_fraction_default)
    values = {}
    for field, (name, kind) in _SETTINGS_ENV.items():
        default = getattr(defaults, field)
        raw = env.get(name)
        if raw is None or not str(raw).strip():
            values[field] = default
            continue
        try:
            value = float(str(raw).strip())
        except ValueError:
            value = math.nan
        ok = math.isfinite(value) and (
            0.0 < value <= 1.0 if kind == "fraction" else 0.0 <= value <= _MAX_SETTING_S)
        if not ok:
            _logger.warning("key_balancer: %s=%r is not valid; using %r", name, raw, default)
            value = default
        values[field] = value
    return Settings(**values)


def _positive_int(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(value) or value <= 0:
        return None
    return int(value)


def _clean_pool_limits(pool, section, raw) -> dict:
    """One pool's row of the limits file, validated: limits are positive ints
    or None (unknown); concurrency bounds are ints >= 1, initial <= max."""
    row = {}
    raw = raw if isinstance(raw, dict) else {}
    for field in LIMIT_FIELDS:
        value = raw.get(field)
        clean = _positive_int(value)
        if value is not None and clean is None:
            _logger.warning("key_balancer: %s.%s.%s=%r is not a positive number; treated as unknown",
                            section, pool, field, value)
        row[field] = clean
    for field in raw:
        if field not in LIMIT_FIELDS and field not in ("initial_concurrency", "max_concurrency"):
            _logger.warning("key_balancer: %s.%s has unknown field %r; ignored", section, pool, field)
    maximum = _positive_int(raw.get("max_concurrency")) or FALLBACK_MAX_CONCURRENCY
    initial = _positive_int(raw.get("initial_concurrency")) or FALLBACK_INITIAL_CONCURRENCY
    row["max_concurrency"] = maximum
    row["initial_concurrency"] = min(initial, maximum)
    return row


def load_limits(path=None) -> dict:
    """Read provider_limits.json -> {"target_fraction": float|None,
    "pools": {pool: row}, "dev": {pool: row}}. A missing or unreadable file
    gives empty sections (every limit unknown, small concurrency, learn from
    429s) and one warning: a broken data file must not stop the backend."""
    path = pathlib.Path(path) if path is not None else CONFIG_PATH
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("top level is not an object")
    except (OSError, ValueError) as exc:
        _logger.warning("key_balancer: cannot read %s (%s); all limits unknown", path, exc)
        data = {}
    fraction = data.get("target_fraction")
    if not (isinstance(fraction, (int, float)) and not isinstance(fraction, bool)
            and 0.0 < fraction <= 1.0):
        fraction = None
    sections = {}
    for section in ("pools", "dev"):
        rows = data.get(section) if isinstance(data.get(section), dict) else {}
        sections[section] = {}
        for pool, raw in rows.items():
            if pool not in model_catalog.POOLS:
                _logger.warning("key_balancer: %s.%s is not a catalog pool; ignored", section, pool)
                continue
            sections[section][pool] = _clean_pool_limits(pool, section, raw)
    return {"target_fraction": fraction, **sections}


# ---------------------------------------------------------------------------
# State
# ---------------------------------------------------------------------------

def _count(value) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    if not math.isfinite(value) or value < 0:
        return 0
    return int(value)


def _split(tokens):
    """(input, output) from an int or a pair."""
    if isinstance(tokens, (tuple, list)) and len(tokens) == 2:
        return _count(tokens[0]), _count(tokens[1])
    return _count(tokens), 0


def _seconds(value) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0.0
    if not math.isfinite(value) or value < 0:
        return 0.0
    return float(value)


class _Entry:
    __slots__ = ("t", "inp", "out", "in_window")

    def __init__(self, t, inp, out):
        self.t, self.inp, self.out, self.in_window = t, inp, out, True


class _Spec:
    """A pool's effective numbers: the file's row scaled by target fraction
    and process share."""
    __slots__ = ("budgets", "rate", "burst", "initial", "maximum")

    def __init__(self, row, settings):
        scale = settings.target_fraction * settings.process_share
        self.budgets = {f: max(1, int(row[f] * scale)) for f in LIMIT_FIELDS if row.get(f)}
        if row.get("rpm"):
            self.rate = settings.target_fraction * row["rpm"] * settings.process_share / 60.0
            self.burst = max(1.0, math.floor(BURST_FRACTION * row["rpm"] * settings.process_share))
        else:
            self.rate = self.burst = None
        share = settings.process_share
        self.maximum = max(1, int(row["max_concurrency"] * share))
        self.initial = min(self.maximum, max(1, int(row["initial_concurrency"] * share)))


class _KeyState:
    def __init__(self, key_env, spec, now):
        self.key_env = key_env
        self.in_flight = 0
        self.conc = spec.initial
        self.window = collections.deque()
        self.w_req = self.w_in = self.w_out = 0
        self.days = collections.deque()     # [minute_index, requests]
        self.day_req = 0
        self.bucket = spec.burst if spec.burst is not None else 0.0
        self.bucket_t = now
        self.blocked_until = 0.0
        self.unhealthy_until = 0.0
        self.failed_at = -math.inf
        self.last_429 = -math.inf
        self.last_raise = now
        self.n429 = 0
        self.granted = 0
        self.wait_total = 0.0


class _Pool:
    def __init__(self, name):
        self.name = name
        self.lock = threading.Lock()
        self.keys = []                      # names, in number order
        self.states = {}
        self.keys_at = -math.inf
        self.spec = None
        self.dev = None
        self.busy = 0


class Lease:
    """One call's claim on one key. Pass it to release() exactly once."""
    __slots__ = ("pool", "key_env", "est_tokens", "started_at", "session_id",
                 "est_input", "est_output", "_entry", "_released")

    def __init__(self, pool, key_env, est_input, est_output, started_at, session_id, entry):
        self.pool = pool
        self.key_env = key_env
        self.est_input = est_input
        self.est_output = est_output
        self.est_tokens = est_input + est_output
        self.started_at = started_at
        self.session_id = session_id
        self._entry = entry
        self._released = False

    def __repr__(self):
        return f"<Lease {self.pool}/{self.key_env} {'released' if self._released else 'open'}>"


# ---------------------------------------------------------------------------
# Balancer
# ---------------------------------------------------------------------------

_WAITER = None


def set_waiter(fn) -> None:
    """Install the function every wait goes through: fn(seconds, session_id)
    sleeps for at most `seconds` and raises to abort the wait (see the module
    docstring). None restores the default, time.sleep."""
    global _WAITER
    _WAITER = fn


def _default_wait(seconds, session_id):
    time.sleep(seconds)


class KeyBalancer:
    def __init__(self, settings=None, limits=None, *, clock=None, wait=None,
                 keys_for_pool=None, use_dev=None):
        self.limits = limits if limits is not None else load_limits()
        self.settings = settings if settings is not None else load_settings(
            target_fraction_default=self.limits.get("target_fraction"))
        self._clock = clock or time.monotonic
        self._wait_fn = wait
        self._keys_for_pool = keys_for_pool or model_catalog.pool_keys
        self._use_dev = use_dev or model_catalog.use_dev_keys
        self._pools = {}
        self._registry_lock = threading.Lock()
        self._warned = set()
        self._unknown_outcomes = set()

    # -- plumbing -----------------------------------------------------------

    def _pool(self, name) -> _Pool:
        if name not in model_catalog.POOLS:
            raise KeyError(f"unknown pool {name!r}")
        with self._registry_lock:
            pool = self._pools.get(name)
            if pool is None:
                pool = self._pools[name] = _Pool(name)
            return pool

    def _wait(self, seconds, session_id):
        (self._wait_fn or _WAITER or _default_wait)(seconds, session_id)

    def _warn_once(self, key, message, *args):
        if key not in self._warned:
            self._warned.add(key)
            _logger.warning(message, *args)

    def _refresh(self, pool, now, force=False):
        """Re-read the pool's keys and limits (lock held)."""
        if not force and now - pool.keys_at < KEYS_REFRESH_S:
            return
        pool.keys_at = now
        dev = bool(self._use_dev())
        if pool.spec is None or dev != pool.dev:
            section = self.limits.get("dev" if dev else "pools", {})
            row = section.get(pool.name)
            if row is None:
                self._warn_once(("no-limits", pool.name, dev),
                                "key_balancer: no limits for pool %r in %s; starting small and learning",
                                pool.name, "dev" if dev else "pools")
                row = _clean_pool_limits(pool.name, "fallback", {})
            pool.spec, pool.dev = _Spec(row, self.settings), dev
            for state in pool.states.values():
                state.conc = max(1, min(state.conc, pool.spec.maximum))
        pool.keys = list(self._keys_for_pool(pool.name))
        for key_env in pool.keys:
            if key_env not in pool.states:
                pool.states[key_env] = _KeyState(key_env, pool.spec, now)

    @staticmethod
    def _prune(state, now):
        while state.window and state.window[0].t <= now - WINDOW_S:
            e = state.window.popleft()
            e.in_window = False
            state.w_req -= 1
            state.w_in -= e.inp
            state.w_out -= e.out
        horizon = int(now // 60) - DAY_MINUTES
        while state.days and state.days[0][0] <= horizon:
            state.day_req -= state.days.popleft()[1]

    @staticmethod
    def _refill(state, spec, now):
        if spec.rate:
            state.bucket = min(spec.burst, state.bucket + (now - state.bucket_t) * spec.rate)
        state.bucket_t = now

    # -- the free test, the score, the wait hint ---------------------------

    @staticmethod
    def _use(state, dim):
        return {"rpm": state.w_req, "tpm": state.w_in + state.w_out, "itpm": state.w_in,
                "otpm": state.w_out, "rpd": state.day_req}[dim]

    def _amount(self, dim, est_in, est_out):
        return {"rpm": 1, "rpd": 1, "tpm": est_in + est_out, "itpm": est_in, "otpm": est_out}[dim]

    def _is_free(self, state, spec, est_in, est_out, now):
        if state.unhealthy_until > now or state.blocked_until > now:
            return False
        if state.in_flight >= state.conc:
            return False
        if spec.rate and state.bucket < 1.0:
            return False
        for dim, budget in spec.budgets.items():
            if self._use(state, dim) + self._amount(dim, est_in, est_out) > budget:
                return False
        return True

    def _score(self, state, spec, est_in, est_out):
        score = state.in_flight / state.conc
        for dim, budget in spec.budgets.items():
            score = max(score, self._use(state, dim) / budget)
        return score

    def _hint(self, state, spec, est_in, est_out, now):
        """Rough seconds until this key could take the call (0.0 when only its
        in-flight calls stand in the way: that frees on a release)."""
        wait = max(0.0, state.blocked_until - now, state.unhealthy_until - now)
        if spec.rate and state.bucket < 1.0:
            wait = max(wait, (1.0 - state.bucket) / spec.rate)
        for dim, budget in spec.budgets.items():
            if dim == "rpd":
                continue
            used, need = self._use(state, dim), self._amount(dim, est_in, est_out)
            if used + need <= budget:
                continue
            for e in state.window:  # oldest first
                used -= {"rpm": 1, "tpm": e.inp + e.out, "itpm": e.inp, "otpm": e.out}[dim]
                if used + need <= budget:
                    wait = max(wait, e.t + WINDOW_S - now)
                    break
        return wait

    # -- acquire ------------------------------------------------------------

    def acquire(self, pool, est_tokens, *, preferred=None, session_id=None, max_wait_s=4.0) -> Lease:
        est_in, est_out = _split(est_tokens)
        p = self._pool(pool)
        start = self._clock()
        deadline = start + _seconds(max_wait_s)
        while True:
            with p.lock:
                now = self._clock()
                self._refresh(p, now)
                if not p.keys:
                    self._warn_once(("no-keys", pool), "key_balancer: pool %r has no configured key", pool)
                    raise PoolHasNoKeys(pool)
                lease, hint = self._try(p, est_in, est_out, preferred, session_id, start, now)
                if lease is not None:
                    return lease
                if hint is None:
                    p.busy += 1
                    raise PoolBusy(pool, None, "too_large")
                if deadline - now <= 0:
                    p.busy += 1
                    raise PoolBusy(pool, hint)
                remaining = deadline - now
            self._wait(min(WAIT_SLICE_S, remaining), session_id)

    def _try(self, p, est_in, est_out, preferred, session_id, start, now):
        """(lease, None) or (None, hint). hint None: the request can never fit."""
        spec = p.spec
        states = [p.states[k] for k in p.keys]
        for state in states:
            self._prune(state, now)
            self._refill(state, spec, now)
        if all(s.unhealthy_until > now for s in states):
            # Nothing is healthy: try the least recently failed key anyway.
            chosen = min(states, key=lambda s: (s.failed_at, p.keys.index(s.key_env)))
            return self._grant(p, chosen, est_in, est_out, session_id, start, now), None
        for dim, budget in spec.budgets.items():
            if dim != "rpd" and self._amount(dim, est_in, est_out) > budget:
                return None, None
        free = [(self._score(s, spec, est_in, est_out), i, s) for i, s in enumerate(states)
                if self._is_free(s, spec, est_in, est_out, now)]
        if free:
            best = min(free, key=lambda t: (t[0], t[1]))
            chosen = best[2]
            if preferred is not None:
                for score, _, state in free:
                    if state.key_env == preferred and score - best[0] <= PREFERRED_MARGIN:
                        chosen = state
                        break
            return self._grant(p, chosen, est_in, est_out, session_id, start, now), None
        hints = [self._hint(s, spec, est_in, est_out, now) for s in states]
        hint = min(hints)
        return None, (hint if hint > 0 else WAIT_SLICE_S)

    def _grant(self, p, state, est_in, est_out, session_id, start, now) -> Lease:
        entry = _Entry(now, est_in, est_out)
        state.window.append(entry)
        state.w_req += 1
        state.w_in += est_in
        state.w_out += est_out
        minute = int(now // 60)
        if state.days and state.days[-1][0] == minute:
            state.days[-1][1] += 1
        else:
            state.days.append([minute, 1])
        state.day_req += 1
        if p.spec.rate:
            state.bucket -= 1.0
        state.in_flight += 1
        state.granted += 1
        state.wait_total += max(0.0, now - start)
        return Lease(p.name, state.key_env, est_in, est_out, now, session_id, entry)

    # -- release ------------------------------------------------------------

    def release(self, lease, *, actual_tokens=None, outcome="ok", retry_after_s=None) -> None:
        if outcome not in OUTCOMES:
            if outcome not in self._unknown_outcomes:
                self._unknown_outcomes.add(outcome)
                _logger.warning("key_balancer: unknown outcome %r treated as server_error", outcome)
            outcome = "server_error"
        p = self._pool(lease.pool)
        with p.lock:
            if lease._released:
                return
            lease._released = True
            state = p.states[lease.key_env]
            now = self._clock()
            state.in_flight = max(0, state.in_flight - 1)
            self._recharge(state, lease._entry, actual_tokens, outcome)
            if outcome == "rate_limited":
                state.n429 += 1
                state.last_429 = now
                state.conc = max(1, state.conc // 2)
                seconds = _seconds(retry_after_s) if retry_after_s is not None else DEFAULT_RETRY_AFTER_S
                seconds = min(BLOCK_MAX_S, max(BLOCK_MIN_S, seconds))
                state.blocked_until = max(state.blocked_until, now + seconds)
                _logger.info("key_balancer: %s/%s rate-limited; blocked %.1fs, concurrency %d",
                             p.name, state.key_env, seconds, state.conc)
            elif outcome in ("auth", "billing"):
                state.unhealthy_until = now + UNHEALTHY_S
                state.failed_at = now
                _logger.warning("key_balancer: %s/%s unhealthy for %ds (%s)",
                                p.name, state.key_env, int(UNHEALTHY_S), outcome)
            elif outcome == "ok":
                if (p.spec is not None and state.conc < p.spec.maximum
                        and now - max(state.last_429, state.last_raise) >= QUIET_S):
                    state.conc += 1
                    state.last_raise = now

    @staticmethod
    def _recharge(state, entry, actual_tokens, outcome):
        """Replace the estimate with the actual tokens. A provider that
        refused the call (429, auth, billing) used none; with no figure given
        for any other outcome the estimate stays."""
        if actual_tokens is not None:
            inp, out = _split(actual_tokens)
        elif outcome in ("rate_limited", "auth", "billing"):
            inp = out = 0
        else:
            return
        if entry.in_window:
            state.w_in += inp - entry.inp
            state.w_out += out - entry.out
        entry.inp, entry.out = inp, out

    # -- queries ------------------------------------------------------------

    def is_blocked(self, key_env) -> bool:
        """True while the key is blocked by a 429 or unhealthy, in any pool."""
        with self._registry_lock:
            pools = list(self._pools.values())
        for p in pools:
            with p.lock:
                state = p.states.get(key_env)
                if state is not None:
                    now = self._clock()
                    if state.blocked_until > now or state.unhealthy_until > now:
                        return True
        return False

    def pool_budgets(self, pool) -> dict:
        """The pool's effective per-key budgets, e.g. {"rpm": 28, "tpm": 5600}.
        A caller sizes max_tokens against these so a call never asks for more
        than one key can ever grant (that would raise PoolBusy "too_large")."""
        p = self._pool(pool)
        with p.lock:
            self._refresh(p, self._clock())
            return dict(p.spec.budgets)

    def mark_unhealthy(self, key_env, seconds=None) -> None:
        """Take `key_env` out of rotation, in every pool that holds it, for
        `seconds` (default UNHEALTHY_S). Used when a caller learns of an auth
        or billing failure outside a lease."""
        span = UNHEALTHY_S if seconds is None else min(_MAX_SETTING_S, _seconds(seconds))
        for name in model_catalog.POOLS:
            p = self._pool(name)
            with p.lock:
                now = self._clock()
                self._refresh(p, now)
                state = p.states.get(key_env)
                if state is None:
                    continue
                state.unhealthy_until = max(state.unhealthy_until, now + span)
                state.failed_at = now
                _logger.warning("key_balancer: %s/%s unhealthy for %ds (marked)",
                                p.name, key_env, int(span))

    def snapshot(self) -> dict:
        """Per pool and key: in-flight, concurrency limit, requests and tokens
        in the last 60 s, requests in the last 24 h, seconds left blocked or
        unhealthy, 429 count, average wait; per pool totals. Key NAMES only.
        Re-reads every pool's keys first."""
        pools = {}
        for name in model_catalog.POOLS:
            p = self._pool(name)
            with p.lock:
                now = self._clock()
                self._refresh(p, now, force=True)
                keys = {}
                for key_env in p.keys:
                    s = p.states[key_env]
                    self._prune(s, now)
                    keys[key_env] = {
                        "in_flight": s.in_flight,
                        "concurrency_limit": s.conc,
                        "max_concurrency": p.spec.maximum,
                        "requests_60s": s.w_req,
                        "tokens_60s": s.w_in + s.w_out,
                        "input_tokens_60s": s.w_in,
                        "output_tokens_60s": s.w_out,
                        "requests_24h": s.day_req,
                        "blocked": s.blocked_until > now,
                        "blocked_for_s": round(max(0.0, s.blocked_until - now), 3),
                        "unhealthy": s.unhealthy_until > now,
                        "unhealthy_for_s": round(max(0.0, s.unhealthy_until - now), 3),
                        "rate_limited_count": s.n429,
                        "granted": s.granted,
                        "avg_wait_s": round(s.wait_total / s.granted, 3) if s.granted else 0.0,
                    }
                pools[name] = {
                    "dev_limits": p.dev,
                    "budgets": dict(p.spec.budgets),
                    "keys": keys,
                    "totals": {
                        "keys": len(keys),
                        "in_flight": sum(k["in_flight"] for k in keys.values()),
                        "requests_60s": sum(k["requests_60s"] for k in keys.values()),
                        "tokens_60s": sum(k["tokens_60s"] for k in keys.values()),
                        "rate_limited_count": sum(k["rate_limited_count"] for k in keys.values()),
                        "pool_busy_count": p.busy,
                    },
                }
        return {"settings": dataclasses.asdict(self.settings), "pools": pools}


# ---------------------------------------------------------------------------
# The process-wide balancer and the module-level API
# ---------------------------------------------------------------------------

_DEFAULT = None
_DEFAULT_LOCK = threading.Lock()


def get_balancer() -> KeyBalancer:
    """The balancer of this process, built on first use from the limits file
    and the environment."""
    global _DEFAULT
    with _DEFAULT_LOCK:
        if _DEFAULT is None:
            _DEFAULT = KeyBalancer()
        return _DEFAULT


def reset_balancer(balancer=None) -> None:
    """Forget all state (tests); optionally install `balancer` instead."""
    global _DEFAULT
    with _DEFAULT_LOCK:
        _DEFAULT = balancer


def acquire(pool, est_tokens, *, preferred=None, session_id=None, max_wait_s=4.0) -> Lease:
    return get_balancer().acquire(pool, est_tokens, preferred=preferred,
                                  session_id=session_id, max_wait_s=max_wait_s)


def release(lease, *, actual_tokens=None, outcome="ok", retry_after_s=None) -> None:
    get_balancer().release(lease, actual_tokens=actual_tokens, outcome=outcome,
                           retry_after_s=retry_after_s)


def is_blocked(key_env) -> bool:
    return get_balancer().is_blocked(key_env)


def pool_budgets(pool) -> dict:
    return get_balancer().pool_budgets(pool)


def mark_unhealthy(key_env, seconds=None) -> None:
    get_balancer().mark_unhealthy(key_env, seconds)


def snapshot() -> dict:
    return get_balancer().snapshot()
