"""
tests/unit/pool_testkit.py -- PV-14: setup shared by the tests that run the REAL
utils/llm_client.py engine.

Since PV-14 every call leases a key from a pool of the key balancer; a step
whose pool has no configured key is skipped and the call ends in
ChainExhaustedError. A test that drives the real engine therefore needs

  * the pool keys in the environment (variables named for the pool, holding the
    placeholder "x"; no key VALUE is used anywhere),
  * a KeyBalancer on a fake clock, so no wait takes real time, and
  * the engine's own backoff sleep (_interruptible_sleep, used for the 5xx
    backoff) replaced by a recorder.

use_pool_keys() does all three; pool_harness() adds the fake bus and emitter
that every such test needs as well.
"""
import os
import threading
from types import SimpleNamespace

from utils import key_balancer as kb
from utils import llm_client

# The first key variable of each pool, the one a test fake is handed.
POOL_KEYS = {
    "groq-120b": ("PROD_GROQ_120B_KEY_1",),
    "groq-20b": ("PROD_GROQ_20B_KEY_1",),
    "gemini": ("PROD_GEMINI_KEY_1",),
    "anthropic": ("PROD_ANTHROPIC_KEY_1",),
}
ALL_POOLS = tuple(POOL_KEYS)

_RESET_ENV = {
    "MINIME_USE_DEV_KEYS", "LLM_TARGET_FRACTION", "LLM_ACQUIRE_WAIT_S",
    "LLM_ACQUIRE_WAIT_LAST_S", "LLM_RETRY_AFTER_MAX_S", "LLM_PROCESS_SHARE",
}


class FakeClock:
    """The balancer's clock and wait: a wait advances time at once."""

    def __init__(self, t=1000.0):
        self.t = t
        self.waits = []
        self._lock = threading.Lock()

    def __call__(self):
        return self.t

    def wait(self, seconds, session_id=None):
        with self._lock:
            self.waits.append(seconds)
            self.t += seconds


class FakeBus:
    def __init__(self):
        self.store = {}

    def read(self, key, default=None):
        return self.store.get(key, default)

    def write(self, key, value, ex=None):
        self.store[key] = value


def clear_key_env(monkeypatch):
    """Removes every PROD_*/DEV_* key variable and the balancer tuning variables."""
    for name in list(os.environ):
        if name.startswith(("PROD_", "DEV_")) or name in _RESET_ENV:
            monkeypatch.delenv(name)


def use_pool_keys(monkeypatch, pools=ALL_POOLS):
    """Clears the key environment, sets the first key of each pool in `pools`,
    and installs a KeyBalancer on a fake clock. Returns SimpleNamespace(clock,
    balancer, sleeps): `sleeps` is every backoff sleep the engine asked for.
    The caller resets the balancer after the test (pool_harness() does)."""
    clear_key_env(monkeypatch)
    for pool in pools:
        for name in POOL_KEYS[pool]:
            monkeypatch.setenv(name, "x")
    clock = FakeClock()
    balancer = kb.KeyBalancer(kb.Settings(), clock=clock, wait=clock.wait)
    kb.reset_balancer(balancer)
    sleeps = []
    monkeypatch.setattr(llm_client, "_interruptible_sleep",
                        lambda seconds, session_id=None: sleeps.append(seconds))
    monkeypatch.setattr(llm_client.random, "uniform", lambda a, b: 0.0)   # jitter off
    return SimpleNamespace(clock=clock, balancer=balancer, sleeps=sleeps)


def pool_harness(monkeypatch, pools=ALL_POOLS):
    """use_pool_keys() plus the fake bus and a silent emitter. Returns
    SimpleNamespace(bus, clock, balancer, sleeps). Use it as a fixture body and
    call kb.reset_balancer() after the yield."""
    bus = FakeBus()
    monkeypatch.setattr(llm_client, "bus_read", bus.read)
    monkeypatch.setattr(llm_client, "bus_write", bus.write)
    monkeypatch.setattr(llm_client, "emit_event", lambda *a, **k: True)
    pool = use_pool_keys(monkeypatch, pools)
    return SimpleNamespace(bus=bus, clock=pool.clock, balancer=pool.balancer, sleeps=pool.sleeps)
