"""
tests/unit/test_key_balancer.py -- PV-07 of the provider consolidation.

utils/key_balancer.py is the rate-limit manager PV-13 and PV-14 wire into the
call path (guide: PD-13, 4.2, 4.6, PV-07). These tests pin its contract before
anything depends on it, with a fake clock and a fake sleep (no test waits for
real time; the two thread tests only yield for a millisecond at a time):

  * the five LLM_* tuning variables and config/provider_limits.json;
  * one key at concurrency 2 never holds more than 2 leases; a wait is at most
    max_wait_s of fake time and ends in PoolBusy, not before and not after;
  * key choice: alternation, load, the `preferred` hint within 0.15;
  * request / token / day windows, null limits, pacing, the oversize request;
  * release: actual tokens, refunds, and learning (429 halves concurrency and
    blocks for clamp(Retry-After, 1, 20); +1 after 20 quiet seconds; auth and
    billing mark a key unhealthy for 5 minutes; all unhealthy still hands one
    out);
  * request_shutdown() and a stopped run end a wait (through the waiter PV-14
    installs, built here from the real llm_client and run_guard functions);
  * keys re-read without a restart, LLM_PROCESS_SHARE, no key value anywhere;
  * the module imports only the catalog and the standard library, and nothing
    imports it yet.
"""
import ast
import logging
import math
import os
import pathlib
import random
import re
import threading
import time

import pytest

from eo import model_catalog as mc
from utils import key_balancer as kb

BACKEND = pathlib.Path(__file__).resolve().parents[2]
SOURCE = (BACKEND / "utils" / "key_balancer.py").read_text(encoding="utf-8")
LIMITS_PATH = BACKEND / "config" / "provider_limits.json"

TUNING = ("LLM_TARGET_FRACTION", "LLM_ACQUIRE_WAIT_S", "LLM_ACQUIRE_WAIT_LAST_S",
          "LLM_RETRY_AFTER_MAX_S", "LLM_PROCESS_SHARE")


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    for name in list(os.environ):
        if name.startswith(("PROD_", "DEV_")) or name in {"MINIME_USE_DEV_KEYS", *TUNING}:
            monkeypatch.delenv(name)
    monkeypatch.setattr(mc, "_WARNED", set())
    kb.reset_balancer()
    kb.set_waiter(None)
    yield
    kb.reset_balancer()
    kb.set_waiter(None)


class FakeClock:
    def __init__(self, t=1000.0):
        self.t = t
        self.waits = []
        self.hooks = []          # called with each wait, before time advances
        self._lock = threading.Lock()

    def __call__(self):
        return self.t

    def wait(self, seconds, session_id=None):
        with self._lock:
            self.waits.append(seconds)
            for hook in list(self.hooks):
                hook()
            self.t += seconds
        time.sleep(0.0005)       # yield to other threads; never waits for a window


def row(**kw):
    """A pool row as the limits file gives it, validated."""
    return kb._clean_pool_limits("groq-120b", "test", {"initial_concurrency": 10,
                                                       "max_concurrency": 10, **kw})


def make(limits=None, keys=("K1",), settings=None, clock=None, pool="groq-120b", **row_kw):
    """A balancer over fixed key names and one limits row for `pool`."""
    clock = clock or FakeClock()
    rows = {pool: limits if limits is not None else row(**row_kw)}
    key_map = {pool: list(keys)} if isinstance(keys, (list, tuple)) else keys
    bal = kb.KeyBalancer(
        settings or kb.Settings(target_fraction=1.0),
        {"target_fraction": None, "pools": rows, "dev": {}},
        clock=clock, wait=clock.wait,
        keys_for_pool=lambda p: key_map.get(p, []), use_dev=lambda: False)
    return bal, clock


def key(bal, key_env="K1", pool="groq-120b"):
    return bal.snapshot()["pools"][pool]["keys"][key_env]


def names(leases):
    return [lease.key_env for lease in leases]


# ---------------------------------------------------------------------------
# Settings and config/provider_limits.json
# ---------------------------------------------------------------------------

def test_defaults_match_env_example():
    text = (BACKEND / ".env.example").read_text(encoding="utf-8")
    values = {m.group(1): m.group(2) for m in re.finditer(r"^(LLM_[A-Z_]+)=(\S+)$", text, re.M)}
    defaults = kb.load_settings({})
    for field, (name, _) in kb._SETTINGS_ENV.items():
        assert float(values[name]) == getattr(defaults, field), name


def test_settings_are_read_from_the_environment():
    s = kb.load_settings({"LLM_TARGET_FRACTION": "0.5", "LLM_ACQUIRE_WAIT_S": " 2 ",
                          "LLM_ACQUIRE_WAIT_LAST_S": "30", "LLM_RETRY_AFTER_MAX_S": "0",
                          "LLM_PROCESS_SHARE": "0.25"})
    assert s == kb.Settings(0.5, 0.25, 2.0, 30.0, 0.0)


@pytest.mark.parametrize("name,raw", [
    ("LLM_TARGET_FRACTION", "abc"), ("LLM_TARGET_FRACTION", "0"), ("LLM_TARGET_FRACTION", "1.5"),
    ("LLM_TARGET_FRACTION", "nan"), ("LLM_PROCESS_SHARE", "-0.1"), ("LLM_PROCESS_SHARE", "inf"),
    ("LLM_ACQUIRE_WAIT_S", "-1"), ("LLM_ACQUIRE_WAIT_LAST_S", "nan"), ("LLM_RETRY_AFTER_MAX_S", "4000"),
])
def test_a_bad_setting_falls_back_to_the_default_with_a_warning(name, raw, caplog):
    with caplog.at_level(logging.WARNING, logger="utils.key_balancer"):
        assert kb.load_settings({name: raw}) == kb.Settings()
    assert name in caplog.text


def test_blank_settings_are_the_defaults_without_a_warning(caplog):
    with caplog.at_level(logging.WARNING, logger="utils.key_balancer"):
        assert kb.load_settings({name: " " for name in TUNING}) == kb.Settings()
    assert caplog.text == ""


def test_the_target_fraction_comes_from_the_file_unless_the_variable_is_set():
    assert kb.load_settings({}, target_fraction_default=0.6).target_fraction == 0.6
    assert kb.load_settings({"LLM_TARGET_FRACTION": "0.9"},
                            target_fraction_default=0.6).target_fraction == 0.9
    assert kb.KeyBalancer().settings.target_fraction == 0.7   # the shipped file says 0.7


def test_the_shipped_limits_file_matches_the_guide():
    data = kb.load_limits()
    assert data["target_fraction"] == 0.7
    assert set(data["pools"]) == set(data["dev"]) == set(mc.POOLS)
    for pool in ("groq-120b", "groq-20b"):
        prod = data["pools"][pool]
        assert (prod["rpm"], prod["tpm"], prod["rpd"]) == (1000, 250000, 500000)
        assert (data["dev"][pool]["rpm"], data["dev"][pool]["tpm"]) == (30, 8000)
    assert (data["pools"]["groq-120b"]["initial_concurrency"],
            data["pools"]["groq-120b"]["max_concurrency"]) == (6, 24)
    assert (data["pools"]["groq-20b"]["initial_concurrency"],
            data["pools"]["groq-20b"]["max_concurrency"]) == (8, 32)
    # Not published / not yet read from a Console: null, the balancer learns them.
    for pool in ("gemini", "anthropic"):
        assert all(data["pools"][pool][f] is None for f in kb.LIMIT_FIELDS)
    for section in ("pools", "dev"):
        for pool, r in data[section].items():
            assert 1 <= r["initial_concurrency"] <= r["max_concurrency"], (section, pool)
    assert data["dev"]["groq-120b"]["max_concurrency"] == 2


def test_the_limits_file_is_valid_json_with_a_dated_note():
    import json
    raw = json.loads(LIMITS_PATH.read_text(encoding="utf-8"))
    assert "2026-" in raw["_note"] and "null means unknown" in raw["_note"]
    assert not re.search(r"(gsk_|sk-ant|AIza)", LIMITS_PATH.read_text(encoding="utf-8"))


def test_a_missing_or_broken_limits_file_means_unknown_limits(tmp_path, caplog):
    with caplog.at_level(logging.WARNING, logger="utils.key_balancer"):
        assert kb.load_limits(tmp_path / "nope.json") == {"target_fraction": None, "pools": {}, "dev": {}}
        bad = tmp_path / "bad.json"
        bad.write_text("{not json")
        assert kb.load_limits(bad)["pools"] == {}
    assert caplog.text.count("cannot read") == 2


def test_bad_values_in_the_limits_file_are_cleaned(tmp_path, caplog):
    path = tmp_path / "l.json"
    path.write_text('{"target_fraction": 5, "pools": {"groq-120b": {"rpm": -1, "tpm": "x", "rpd": 10.9,'
                    ' "bogus": 1, "initial_concurrency": 9, "max_concurrency": 3}, "nonsense": {}}}')
    with caplog.at_level(logging.WARNING, logger="utils.key_balancer"):
        data = kb.load_limits(path)
    r = data["pools"]["groq-120b"]
    assert data["target_fraction"] is None and "nonsense" not in data["pools"]
    assert (r["rpm"], r["tpm"], r["rpd"]) == (None, None, 10)
    assert (r["initial_concurrency"], r["max_concurrency"]) == (3, 3)
    assert "bogus" in caplog.text


# ---------------------------------------------------------------------------
# Concurrency and bounded waits
# ---------------------------------------------------------------------------

def test_eight_threads_on_one_key_at_concurrency_two_hold_at_most_two_leases():
    bal, clock = make(initial_concurrency=2, max_concurrency=2)
    holding, peak, done = [0], [0], []
    lock = threading.Lock()

    def worker():
        lease = bal.acquire("groq-120b", 10, max_wait_s=10_000)
        with lock:
            holding[0] += 1
            peak[0] = max(peak[0], holding[0])
        time.sleep(0.003)
        with lock:
            holding[0] -= 1
        bal.release(lease)
        done.append(1)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert len(done) == 8 and peak[0] == 2
    assert key(bal)["in_flight"] == 0


def test_the_third_call_waits_and_gets_a_lease_when_one_is_released():
    bal, clock = make(initial_concurrency=2, max_concurrency=2)
    first, second = bal.acquire("groq-120b", 1), bal.acquire("groq-120b", 1)
    clock.hooks.append(lambda: bal.release(first) if not first._released else None)
    third = bal.acquire("groq-120b", 1)
    assert third.key_env == "K1" and clock.waits == [kb.WAIT_SLICE_S]
    assert key(bal)["in_flight"] == 2 and not second._released


def test_a_four_second_budget_ends_in_pool_busy_after_exactly_four_fake_seconds():
    bal, clock = make(initial_concurrency=1, max_concurrency=1)
    bal.acquire("groq-120b", 1)
    start = clock.t
    with pytest.raises(kb.PoolBusy) as info:
        bal.acquire("groq-120b", 1, max_wait_s=4.0)
    assert clock.t - start == pytest.approx(4.0)
    assert len(clock.waits) == 16 and max(clock.waits) == kb.WAIT_SLICE_S
    assert info.value.pool == "groq-120b" and info.value.reason == "busy"
    assert info.value.wait_hint_s == kb.WAIT_SLICE_S      # only an in-flight call is in the way
    assert key(bal)["in_flight"] == 1
    assert bal.snapshot()["pools"]["groq-120b"]["totals"]["pool_busy_count"] == 1


def test_a_zero_budget_does_not_wait():
    bal, clock = make(initial_concurrency=1, max_concurrency=1)
    bal.acquire("groq-120b", 1)
    with pytest.raises(kb.PoolBusy):
        bal.acquire("groq-120b", 1, max_wait_s=0)
    assert clock.waits == []


def test_a_free_key_is_granted_without_any_wait():
    bal, clock = make()
    lease = bal.acquire("groq-120b", 5, session_id="s1")
    assert (lease.pool, lease.key_env, lease.est_tokens, lease.session_id) == ("groq-120b", "K1", 5, "s1")
    assert clock.waits == [] and "K1" in repr(lease)


def test_pool_busy_hint_for_a_blocked_key_is_the_time_left():
    bal, clock = make()
    bal.release(bal.acquire("groq-120b", 1), outcome="rate_limited", retry_after_s=10)
    with pytest.raises(kb.PoolBusy) as info:
        bal.acquire("groq-120b", 1, max_wait_s=0)
    assert info.value.wait_hint_s == pytest.approx(10.0)


def test_a_pool_with_no_configured_key_raises_pool_has_no_keys_and_warns_once(caplog):
    bal, _ = make(keys={"gemini": []}, pool="gemini")
    with caplog.at_level(logging.WARNING, logger="utils.key_balancer"):
        for _ in range(2):
            with pytest.raises(kb.PoolBusy) as info:
                bal.acquire("gemini", 1)
            assert isinstance(info.value, kb.PoolHasNoKeys) and info.value.reason == "no_keys"
    assert caplog.text.count("has no configured key") == 1


def test_an_unknown_pool_is_a_key_error():
    bal, _ = make()
    with pytest.raises(KeyError):
        bal.acquire("groq", 1)


# ---------------------------------------------------------------------------
# Choosing a key
# ---------------------------------------------------------------------------

def test_two_keys_with_equal_load_alternate():
    bal, _ = make(keys=("K1", "K2"))
    assert names([bal.acquire("groq-120b", 1) for _ in range(6)]) == ["K1", "K2"] * 3


def test_the_less_loaded_key_is_chosen():
    bal, _ = make(keys=("K1", "K2"))
    leases = [bal.acquire("groq-120b", 1) for _ in range(3)]       # K1, K2, K1
    bal.release(leases[1])                                         # K2 is idle again
    assert key(bal, "K1")["in_flight"] == 2 and key(bal, "K2")["in_flight"] == 0
    assert bal.acquire("groq-120b", 1).key_env == "K2"


def test_the_load_score_includes_the_token_window():
    bal, _ = make(keys=("K1", "K2"), tpm=1000)
    bal.acquire("groq-120b", 800)                  # K1: 80% of its token budget
    assert names([bal.acquire("groq-120b", 10), bal.acquire("groq-120b", 10)]) == ["K2", "K2"]


def test_preferred_wins_only_when_within_015_of_the_best():
    bal, _ = make(keys=("K1", "K2"))
    bal.acquire("groq-120b", 1)                                  # K1 at 1/10 = 0.1
    assert bal.acquire("groq-120b", 1, preferred="K1").key_env == "K1"   # 0.1 vs 0.0: within 0.15
    assert bal.acquire("groq-120b", 1, preferred="K1").key_env == "K2"   # K1 at 0.2 vs 0.0: not


def test_preferred_is_a_hint_never_a_pin():
    bal, _ = make(keys=("K1", "K2"), tpm=100)
    bal.acquire("groq-120b", 100)                                # K1's token window is full
    assert bal.acquire("groq-120b", 10, preferred="K1").key_env == "K2"
    assert bal.acquire("groq-120b", 10, preferred="NOT_A_KEY").key_env == "K2"


def test_a_key_with_a_full_token_window_is_skipped_until_the_window_slides():
    bal, clock = make(keys=("K1", "K2"), tpm=1000)
    bal.acquire("groq-120b", 1000)
    bal.acquire("groq-120b", 1000)
    with pytest.raises(kb.PoolBusy) as info:
        bal.acquire("groq-120b", 1, max_wait_s=0)
    assert info.value.wait_hint_s == pytest.approx(60.0)
    clock.t += 60
    assert bal.acquire("groq-120b", 1000).key_env == "K1"


def test_the_window_frees_a_slot_when_the_oldest_call_leaves_it():
    bal, clock = make(rpm=2)
    first = bal.acquire("groq-120b", 1)
    clock.t += 30
    bal.acquire("groq-120b", 1)
    clock.t += 1
    with pytest.raises(kb.PoolBusy) as info:
        bal.acquire("groq-120b", 1, max_wait_s=0)
    assert info.value.wait_hint_s == pytest.approx(29.0)
    bal.release(first)
    start = clock.t
    assert bal.acquire("groq-120b", 1, max_wait_s=30.0)          # the first call is 60 s old after 29 s
    assert 29.0 <= clock.t - start <= 29.5


def test_null_limits_are_ignored():
    bal, clock = make(rpm=None, tpm=None, rpd=None, itpm=None, otpm=None)
    assert all(bal.acquire("groq-120b", (10**9, 10**9), max_wait_s=0) for _ in range(9))
    assert clock.waits == []


def test_input_and_output_budgets_are_separate_for_a_token_pair():
    bal, _ = make(itpm=1000, otpm=100)
    bal.acquire("groq-120b", (900, 50))
    bal.acquire("groq-120b", (100, 50))
    with pytest.raises(kb.PoolBusy):
        bal.acquire("groq-120b", (0, 1), max_wait_s=0)
    with pytest.raises(kb.PoolBusy):
        bal.acquire("groq-120b", (1, 0), max_wait_s=0)


def test_tpm_counts_input_plus_output_and_a_plain_int_counts_as_input():
    bal, _ = make(tpm=1000, itpm=900)
    bal.acquire("groq-120b", (400, 100))
    bal.acquire("groq-120b", 400)
    assert key(bal)["input_tokens_60s"] == 800 and key(bal)["output_tokens_60s"] == 100
    with pytest.raises(kb.PoolBusy):
        bal.acquire("groq-120b", 101, max_wait_s=0)


def test_a_request_that_can_never_fit_fails_at_once_instead_of_waiting():
    bal, clock = make(tpm=8000, settings=kb.Settings(target_fraction=0.7))   # budget 5600
    with pytest.raises(kb.PoolBusy) as info:
        bal.acquire("groq-120b", 6000, max_wait_s=20)
    assert info.value.reason == "too_large" and info.value.wait_hint_s is None
    assert clock.waits == []
    assert bal.acquire("groq-120b", 5600, max_wait_s=0)


def test_the_budget_is_the_limit_times_target_fraction_times_process_share():
    bal, _ = make(tpm=1000, settings=kb.Settings(target_fraction=0.7, process_share=0.5))
    assert bal.snapshot()["pools"]["groq-120b"]["budgets"] == {"tpm": 350}
    assert sum(1 for _ in range(10) if _try_acquire(bal, 100)) == 3


def _try_acquire(bal, tokens=1):
    try:
        return bal.acquire("groq-120b", tokens, max_wait_s=0)
    except kb.PoolBusy:
        return None


def test_requests_per_day_hold_until_the_oldest_call_is_a_day_old():
    bal, clock = make(rpd=3)
    for _ in range(3):
        bal.release(bal.acquire("groq-120b", 1))
        clock.t += 120
    with pytest.raises(kb.PoolBusy):
        bal.acquire("groq-120b", 1, max_wait_s=0)
    assert key(bal)["requests_24h"] == 3
    clock.t = 1000 + 86_400 + 60
    assert bal.acquire("groq-120b", 1, max_wait_s=0)
    assert key(bal)["requests_24h"] <= 3


def test_pacing_allows_a_burst_of_ten_percent_of_rpm_then_the_sustained_rate():
    bal, clock = make(rpm=600, initial_concurrency=100, max_concurrency=100)   # 10/s, burst 60
    for _ in range(60):
        bal.acquire("groq-120b", 1, max_wait_s=0)
    with pytest.raises(kb.PoolBusy):
        bal.acquire("groq-120b", 1, max_wait_s=0)
    assert clock.waits == []
    lease = bal.acquire("groq-120b", 1, max_wait_s=1)   # one 0.25 s slice refills 2.5 calls
    assert lease and clock.waits == [kb.WAIT_SLICE_S]


def test_no_known_rpm_means_no_pacing():
    bal, clock = make(rpm=None, initial_concurrency=2000, max_concurrency=2000)
    assert all(bal.acquire("groq-120b", 1, max_wait_s=0) for _ in range(1000))
    assert clock.waits == []


# ---------------------------------------------------------------------------
# release: tokens
# ---------------------------------------------------------------------------

def test_release_replaces_the_estimate_with_the_actual_tokens():
    bal, _ = make(tpm=1000)
    lease = bal.acquire("groq-120b", 500)
    bal.release(lease, actual_tokens=(100, 50))
    assert (key(bal)["input_tokens_60s"], key(bal)["output_tokens_60s"]) == (100, 50)
    assert bal.acquire("groq-120b", 800, max_wait_s=0)


def test_actual_tokens_may_exceed_the_estimate():
    bal, _ = make(tpm=1000)
    bal.release(bal.acquire("groq-120b", 10), actual_tokens=1200)
    assert key(bal)["tokens_60s"] == 1200
    with pytest.raises(kb.PoolBusy):
        bal.acquire("groq-120b", 1, max_wait_s=0)


@pytest.mark.parametrize("outcome,kept", [("ok", 300), ("timeout", 300), ("server_error", 300),
                                           ("cancelled", 300), ("rate_limited", 0), ("auth", 0),
                                           ("billing", 0)])
def test_without_an_actual_figure_only_a_refusal_refunds_the_estimate(outcome, kept):
    bal, _ = make(tpm=1000)
    bal.release(bal.acquire("groq-120b", 300), outcome=outcome)
    assert key(bal)["tokens_60s"] == kept
    assert key(bal)["requests_60s"] == 1                 # the request always counts


def test_a_lease_is_released_once():
    bal, _ = make()
    lease = bal.acquire("groq-120b", 10)
    bal.release(lease)
    bal.release(lease, outcome="rate_limited")
    assert key(bal)["in_flight"] == 0 and key(bal)["rate_limited_count"] == 0


def test_release_after_the_call_left_the_window_does_not_go_negative():
    bal, clock = make(tpm=1000)
    lease = bal.acquire("groq-120b", 500)
    clock.t += 120
    bal.release(lease, actual_tokens=10)
    assert key(bal)["tokens_60s"] == 0 and key(bal)["requests_60s"] == 0


def test_an_unknown_outcome_is_logged_and_treated_as_a_server_error(caplog):
    bal, _ = make()
    with caplog.at_level(logging.WARNING, logger="utils.key_balancer"):
        bal.release(bal.acquire("groq-120b", 1), outcome="weird")
    assert "weird" in caplog.text and key(bal)["in_flight"] == 0 and not key(bal)["blocked"]


# ---------------------------------------------------------------------------
# release: learning
# ---------------------------------------------------------------------------

def test_a_429_halves_concurrency_blocks_the_key_and_the_next_call_uses_the_other_key():
    bal, clock = make(keys=("K1", "K2"), initial_concurrency=6, max_concurrency=24)
    lease = bal.acquire("groq-120b", 1)
    assert lease.key_env == "K1"
    bal.release(lease, outcome="rate_limited", retry_after_s=3)
    k1 = key(bal, "K1")
    assert k1["concurrency_limit"] == 3 and k1["blocked"] and k1["blocked_for_s"] == 3.0
    assert k1["rate_limited_count"] == 1 and bal.is_blocked("K1") and not bal.is_blocked("K2")
    assert names([bal.acquire("groq-120b", 1, max_wait_s=0) for _ in range(3)]) == ["K2", "K2", "K2"]
    assert clock.waits == []


def test_with_a_single_key_a_short_retry_after_is_waited_out_within_the_budget():
    bal, clock = make()
    bal.release(bal.acquire("groq-120b", 1), outcome="rate_limited", retry_after_s=3)
    start = clock.t
    assert bal.acquire("groq-120b", 1, max_wait_s=4).key_env == "K1"
    assert clock.t - start == pytest.approx(3.0)


def test_with_a_single_key_a_short_budget_raises_pool_busy():
    bal, clock = make()
    bal.release(bal.acquire("groq-120b", 1), outcome="rate_limited", retry_after_s=3)
    start = clock.t
    with pytest.raises(kb.PoolBusy):
        bal.acquire("groq-120b", 1, max_wait_s=2)
    assert clock.t - start == pytest.approx(2.0)


@pytest.mark.parametrize("given,blocked", [(60, 20.0), (3, 3.0), (0, 1.0), (0.2, 1.0), ("7", 7.0),
                                           (None, kb.DEFAULT_RETRY_AFTER_S), (math.nan, 1.0)])
def test_the_block_is_the_retry_after_clamped_to_one_to_twenty_seconds(given, blocked):
    bal, _ = make()
    bal.release(bal.acquire("groq-120b", 1), outcome="rate_limited", retry_after_s=given)
    expected = blocked if given != "7" else 1.0       # a string is not a number: the floor
    assert key(bal)["blocked_for_s"] == pytest.approx(expected)


def test_a_block_is_never_shortened_by_a_later_429():
    bal, _ = make(initial_concurrency=4, max_concurrency=4)
    a, b = bal.acquire("groq-120b", 1), bal.acquire("groq-120b", 1)
    bal.release(a, outcome="rate_limited", retry_after_s=15)
    bal.release(b, outcome="rate_limited", retry_after_s=2)
    assert key(bal)["blocked_for_s"] == pytest.approx(15.0)


def test_concurrency_never_halves_below_one():
    bal, clock = make(initial_concurrency=3, max_concurrency=3)
    for expected in (1, 1, 1):
        bal.release(bal.acquire("groq-120b", 1), outcome="rate_limited", retry_after_s=1)
        clock.t += 2
        assert key(bal)["concurrency_limit"] == expected


def test_concurrency_grows_by_one_after_twenty_quiet_seconds_up_to_the_maximum():
    bal, clock = make(initial_concurrency=2, max_concurrency=4)

    def ok():
        bal.release(bal.acquire("groq-120b", 1))
        return key(bal)["concurrency_limit"]

    assert ok() == 2                     # not quiet for 20 s yet
    clock.t += 19.9
    assert ok() == 2
    clock.t += 0.1
    assert ok() == 3
    assert ok() == 3                     # one step per quiet period
    clock.t += 20
    assert ok() == 4
    clock.t += 100
    assert ok() == 4                     # never above max_concurrency


def test_a_429_restarts_the_quiet_period():
    bal, clock = make(initial_concurrency=4, max_concurrency=8)
    clock.t += 100
    bal.release(bal.acquire("groq-120b", 1), outcome="rate_limited", retry_after_s=1)   # 4 -> 2
    clock.t += 19
    bal.release(bal.acquire("groq-120b", 1))
    assert key(bal)["concurrency_limit"] == 2             # only 19 s since the 429
    clock.t += 1
    bal.release(bal.acquire("groq-120b", 1))
    assert key(bal)["concurrency_limit"] == 3


def test_only_ok_calls_raise_concurrency():
    bal, clock = make(initial_concurrency=2, max_concurrency=4)
    clock.t += 100
    for outcome in ("timeout", "server_error", "cancelled"):
        bal.release(bal.acquire("groq-120b", 1), outcome=outcome)
    assert key(bal)["concurrency_limit"] == 2


@pytest.mark.parametrize("outcome", ["auth", "billing"])
def test_an_auth_or_billing_failure_marks_the_key_unhealthy_for_five_minutes(outcome):
    bal, clock = make(keys=("K1", "K2"))
    bal.release(bal.acquire("groq-120b", 1), outcome=outcome)
    assert key(bal, "K1")["unhealthy"] and key(bal, "K1")["unhealthy_for_s"] == 300.0
    assert bal.is_blocked("K1")
    assert names([bal.acquire("groq-120b", 1) for _ in range(3)]) == ["K2"] * 3
    clock.t += 299
    assert bal.is_blocked("K1")
    clock.t += 1
    assert not bal.is_blocked("K1") and not key(bal, "K1")["unhealthy"]
    assert "K1" in names([bal.acquire("groq-120b", 1) for _ in range(3)])


def test_with_every_key_unhealthy_the_least_recently_failed_one_is_still_handed_out():
    bal, clock = make(keys=("K1", "K2"), initial_concurrency=1, max_concurrency=1)
    first = bal.acquire("groq-120b", 1)
    bal.release(first, outcome="auth")                    # K1 fails first (it was chosen first)
    clock.t += 10
    second = bal.acquire("groq-120b", 1)
    assert second.key_env == "K2"
    bal.release(second, outcome="billing")
    clock.t += 10
    held = bal.acquire("groq-120b", 1, max_wait_s=0)
    assert held.key_env == "K1"                           # failed longest ago
    again = bal.acquire("groq-120b", 1, max_wait_s=0)     # even over its concurrency limit
    assert again.key_env == "K1"


def test_is_blocked_is_false_for_an_unknown_key():
    bal, _ = make()
    assert bal.is_blocked("NOPE") is False


# ---------------------------------------------------------------------------
# Shutdown and stopped runs end a wait (the waiter PV-14 installs)
# ---------------------------------------------------------------------------

@pytest.fixture
def pv14_waiter(monkeypatch):
    """The waiter exactly as PV-14 builds it from the real functions."""
    from eo import run_guard
    from utils import llm_client

    def waiter(seconds, session_id):
        run_guard.raise_if_stopped(session_id)
        llm_client._interruptible_sleep(seconds, session_id)

    yield llm_client, run_guard, waiter
    llm_client._SHUTDOWN_REQUESTED.clear()


def _busy_balancer(clock, waiter):
    bal = kb.KeyBalancer(kb.Settings(target_fraction=1.0),
                         {"target_fraction": None, "pools": {"groq-120b": row()}, "dev": {}},
                         clock=clock, wait=waiter, keys_for_pool=lambda p: ["K1"], use_dev=lambda: False)
    bal.release(bal.acquire("groq-120b", 1), outcome="rate_limited", retry_after_s=20)
    return bal


def test_request_shutdown_during_a_wait_raises_shutdown_requested(pv14_waiter, monkeypatch):
    llm_client, _, waiter = pv14_waiter
    clock = FakeClock()
    # _interruptible_sleep() waits on the shutdown event itself (no plain sleep
    # in llm_client.py): advance the fake clock, then ask for the shutdown; the
    # real Event.wait() returns True once the event is set, so does this one.
    def fake_wait(seconds):
        clock.t += seconds
        llm_client.request_shutdown()
        return True
    monkeypatch.setattr(llm_client._SHUTDOWN_REQUESTED, "wait", fake_wait)
    bal = _busy_balancer(clock, waiter)
    start = clock.t
    with pytest.raises(llm_client.ShutdownRequested):
        bal.acquire("groq-120b", 1, session_id="sess-sd", max_wait_s=20)
    assert clock.t - start < 1.0                         # ended at once, not after 20 s


def test_a_stopped_run_during_a_wait_raises_run_stopped(pv14_waiter, monkeypatch):
    llm_client, run_guard, waiter = pv14_waiter
    clock = FakeClock()
    def fake_wait(seconds):
        clock.t += seconds
        run_guard.request_cancel("sess-stop", "user pressed stop")
        return False                                     # the event itself stays unset
    monkeypatch.setattr(llm_client._SHUTDOWN_REQUESTED, "wait", fake_wait)
    bal = _busy_balancer(clock, waiter)
    with pytest.raises(llm_client.RunStopped):
        bal.acquire("groq-120b", 1, session_id="sess-stop", max_wait_s=20)


def test_the_module_level_api_waits_through_the_installed_waiter():
    seen = []
    clock = FakeClock()
    bal = kb.KeyBalancer(kb.Settings(target_fraction=1.0),
                         {"target_fraction": None, "pools": {"groq-120b": row(initial_concurrency=1, max_concurrency=1)}, "dev": {}},
                         clock=clock, keys_for_pool=lambda p: ["K1"], use_dev=lambda: False)
    kb.reset_balancer(bal)
    kb.set_waiter(lambda s, sid: (seen.append((s, sid)), clock.__setattr__("t", clock.t + s)))
    lease = kb.acquire("groq-120b", 1)
    assert not kb.is_blocked("K1")
    with pytest.raises(kb.PoolBusy):
        kb.acquire("groq-120b", 1, session_id="sx", max_wait_s=0.5)
    assert seen == [(0.25, "sx"), (0.25, "sx")]
    kb.release(lease, actual_tokens=3, outcome="ok")
    assert kb.snapshot()["pools"]["groq-120b"]["keys"]["K1"]["tokens_60s"] == 3


# ---------------------------------------------------------------------------
# Keys, process share, snapshot, secrets
# ---------------------------------------------------------------------------

def test_a_second_key_set_in_the_environment_appears_without_a_restart(monkeypatch):
    clock = FakeClock()
    monkeypatch.setenv("PROD_GROQ_120B_KEY_1", "x")
    bal = kb.KeyBalancer(kb.Settings(), clock=clock, wait=clock.wait)
    assert list(bal.snapshot()["pools"]["groq-120b"]["keys"]) == ["PROD_GROQ_120B_KEY_1"]
    monkeypatch.setenv("PROD_GROQ_120B_KEY_2", "y")
    assert list(bal.snapshot()["pools"]["groq-120b"]["keys"]) == ["PROD_GROQ_120B_KEY_1", "PROD_GROQ_120B_KEY_2"]


def test_acquire_rereads_the_keys_every_few_seconds(monkeypatch):
    clock = FakeClock()
    monkeypatch.setenv("PROD_GROQ_120B_KEY_1", "x")
    bal = kb.KeyBalancer(kb.Settings(), clock=clock, wait=clock.wait)
    assert bal.acquire("groq-120b", 1).key_env == "PROD_GROQ_120B_KEY_1"
    monkeypatch.setenv("PROD_GROQ_120B_KEY_2", "y")
    assert bal.acquire("groq-120b", 1).key_env == "PROD_GROQ_120B_KEY_1"   # not re-read yet
    clock.t += kb.KEYS_REFRESH_S
    assert bal.acquire("groq-120b", 1).key_env == "PROD_GROQ_120B_KEY_2"


def test_the_real_catalog_and_limits_file_give_the_guides_budgets(monkeypatch):
    monkeypatch.setenv("PROD_GROQ_120B_KEY_1", "x")
    pools = kb.KeyBalancer().snapshot()["pools"]
    assert pools["groq-120b"]["budgets"] == {"rpm": 700, "tpm": 175_000, "rpd": 350_000}
    assert pools["gemini"]["budgets"] == {} and pools["anthropic"]["budgets"] == {}
    assert pools["groq-120b"]["dev_limits"] is False


def test_dev_mode_uses_the_dev_section_and_the_dev_key(monkeypatch):
    monkeypatch.setenv("MINIME_USE_DEV_KEYS", "1")
    monkeypatch.setenv("DEV_GROQ_API_KEY", "x")
    monkeypatch.setenv("PROD_GROQ_120B_KEY_1", "y")
    clock = FakeClock()
    bal = kb.KeyBalancer(kb.Settings(), clock=clock, wait=clock.wait)
    pool = bal.snapshot()["pools"]["groq-120b"]
    assert list(pool["keys"]) == ["DEV_GROQ_API_KEY"] and pool["dev_limits"] is True
    assert pool["budgets"] == {"rpm": 21, "tpm": 5600, "rpd": 700}
    assert pool["keys"]["DEV_GROQ_API_KEY"]["max_concurrency"] == 2
    with pytest.raises(kb.PoolBusy) as info:           # a prompt over the free tier's tpm budget
        bal.acquire("groq-120b", 6000)
    assert info.value.reason == "too_large"


def test_process_share_scales_the_limits_and_the_concurrency(monkeypatch):
    monkeypatch.setenv("LLM_PROCESS_SHARE", "0.5")
    monkeypatch.setenv("PROD_GROQ_120B_KEY_1", "x")
    pool = kb.KeyBalancer().snapshot()["pools"]["groq-120b"]
    assert pool["budgets"] == {"rpm": 350, "tpm": 87_500, "rpd": 175_000}
    assert pool["keys"]["PROD_GROQ_120B_KEY_1"]["concurrency_limit"] == 3       # 6 x 0.5
    assert pool["keys"]["PROD_GROQ_120B_KEY_1"]["max_concurrency"] == 12        # 24 x 0.5


def test_the_snapshot_reports_every_pool_with_totals_and_the_settings():
    bal, clock = make(keys=("K1", "K2"))
    a = bal.acquire("groq-120b", (10, 5))
    clock.t += 2
    bal.release(bal.acquire("groq-120b", 1), outcome="rate_limited", retry_after_s=4)
    snap = bal.snapshot()
    assert set(snap["pools"]) == set(mc.POOLS) and snap["settings"]["target_fraction"] == 1.0
    k1 = snap["pools"]["groq-120b"]["keys"]["K1"]
    assert set(k1) >= {"in_flight", "concurrency_limit", "requests_60s", "tokens_60s", "blocked_for_s",
                       "unhealthy_for_s", "rate_limited_count", "avg_wait_s"}
    totals = snap["pools"]["groq-120b"]["totals"]
    assert totals["keys"] == 2 and totals["in_flight"] == 1 and totals["rate_limited_count"] == 1
    assert totals["requests_60s"] == 2 and totals["tokens_60s"] == 15 + 0
    assert not a._released


def test_the_average_wait_is_per_granted_call():
    bal, clock = make(initial_concurrency=1, max_concurrency=1)
    first = bal.acquire("groq-120b", 1)
    clock.hooks.append(lambda: bal.release(first) if not first._released else None)
    bal.acquire("groq-120b", 1)
    assert key(bal)["avg_wait_s"] == pytest.approx(0.125)            # (0 + 0.25) / 2


def test_only_key_names_are_logged_or_reported(monkeypatch, caplog):
    secret = "gsk_" + "Z" * 40
    monkeypatch.setenv("PROD_GROQ_120B_KEY_1", secret)
    clock = FakeClock()
    bal = kb.KeyBalancer(kb.Settings(), clock=clock, wait=clock.wait)
    with caplog.at_level(logging.DEBUG, logger="utils.key_balancer"):
        lease = bal.acquire("groq-120b", 10)
        bal.release(lease, outcome="rate_limited", retry_after_s=2)
        bal.release(bal.acquire("groq-120b", 10, max_wait_s=5), outcome="auth")
        snap = bal.snapshot()
        bal.is_blocked("PROD_GROQ_120B_KEY_1")
    assert "PROD_GROQ_120B_KEY_1" in caplog.text
    assert secret not in caplog.text and secret not in repr(snap) and secret not in repr(lease)


# ---------------------------------------------------------------------------
# Bookkeeping invariant
# ---------------------------------------------------------------------------

def test_window_sums_always_equal_the_entries_they_hold():
    rng = random.Random(11)
    bal, clock = make(keys=("K1", "K2"), rpm=40, tpm=6000, rpd=500, initial_concurrency=5, max_concurrency=5)
    open_leases = []
    for _ in range(3000):
        op = rng.random()
        if op < 0.4:
            try:
                open_leases.append(bal.acquire("groq-120b", (rng.randint(0, 300), rng.randint(0, 300)),
                                               preferred=rng.choice([None, "K1", "K2"]), max_wait_s=0))
            except kb.PoolBusy:
                pass
        elif op < 0.8 and open_leases:
            lease = open_leases.pop(rng.randrange(len(open_leases)))
            bal.release(lease, outcome=rng.choice(kb.OUTCOMES), retry_after_s=rng.choice([None, 1, 30]),
                        actual_tokens=rng.choice([None, 10, (5, 5), (400, 400)]))
        else:
            clock.t += rng.choice([0.3, 3, 20, 61, 4000])
        pool = bal._pool("groq-120b")
        for state in pool.states.values():
            bal._prune(state, clock.t)
            assert state.w_req == len(state.window)
            assert state.w_in == sum(e.inp for e in state.window)
            assert state.w_out == sum(e.out for e in state.window)
            assert state.day_req == sum(c for _, c in state.days)
            assert min(state.w_req, state.w_in, state.w_out, state.day_req) >= 0
            assert state.in_flight == sum(1 for lease in open_leases if lease.key_env == state.key_env)
            assert 1 <= state.conc <= pool.spec.maximum


# ---------------------------------------------------------------------------
# pool_budgets and mark_unhealthy (added by PV-14)
# ---------------------------------------------------------------------------

def test_pool_budgets_are_the_effective_per_key_numbers():
    bal, _ = make(rpm=30, tpm=8000)
    assert bal.pool_budgets("groq-120b") == {"rpm": 30, "tpm": 8000}


def test_pool_budgets_follow_the_target_fraction_and_process_share():
    bal, _ = make(settings=kb.Settings(target_fraction=0.5, process_share=0.5), rpm=40, tpm=8000)
    assert bal.pool_budgets("groq-120b") == {"rpm": 10, "tpm": 2000}


def test_pool_budgets_is_a_copy_and_an_unknown_pool_is_a_key_error():
    bal, _ = make(tpm=100)
    bal.pool_budgets("groq-120b")["tpm"] = 1
    assert bal.pool_budgets("groq-120b") == {"tpm": 100}
    with pytest.raises(KeyError):
        bal.pool_budgets("no-such-pool")


def test_mark_unhealthy_skips_the_key_until_the_time_is_up():
    bal, clock = make(keys=("K1", "K2"))
    bal.mark_unhealthy("K1")
    assert bal.is_blocked("K1") and not bal.is_blocked("K2")
    assert names([bal.acquire("groq-120b", 1, max_wait_s=0) for _ in range(3)]) == ["K2", "K2", "K2"]
    clock.t += kb.UNHEALTHY_S + 1
    assert not bal.is_blocked("K1")
    assert key(bal, "K1")["unhealthy"] is False


def test_mark_unhealthy_takes_an_explicit_duration_and_never_shortens():
    bal, clock = make(keys=("K1", "K2"))
    bal.mark_unhealthy("K1", 10)
    assert key(bal, "K1")["unhealthy_for_s"] == 10.0
    bal.mark_unhealthy("K1", 2)
    assert key(bal, "K1")["unhealthy_for_s"] == 10.0


def test_mark_unhealthy_on_an_unknown_key_is_a_no_op():
    bal, _ = make(keys=("K1",))
    bal.mark_unhealthy("NOT_A_KEY")
    assert not bal.is_blocked("NOT_A_KEY") and not bal.is_blocked("K1")


def test_the_module_level_wrappers_use_the_process_balancer():
    bal, _ = make(keys=("K1", "K2"), tpm=500)
    kb.reset_balancer(bal)
    assert kb.pool_budgets("groq-120b") == {"tpm": 500}
    kb.mark_unhealthy("K2")
    assert kb.is_blocked("K2")


# ---------------------------------------------------------------------------
# Static guarantees
# ---------------------------------------------------------------------------

def _imports(source):
    found = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            found |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            found.add(node.module or "")
            found |= {f"{node.module}.{alias.name}" for alias in node.names}
    return found


def test_the_module_imports_only_the_catalog_and_the_standard_library():
    allowed = {"__future__", "__future__.annotations", "collections", "dataclasses", "json", "logging", "math", "os",
               "pathlib", "threading", "time", "eo", "eo.model_catalog"}
    assert {name for name in _imports(SOURCE)} - allowed == set()
    assert "llm_client" not in "".join(_imports(SOURCE))


def test_the_module_never_calls_sleep_itself_except_the_default_waiter():
    calls = [n for n in ast.walk(ast.parse(SOURCE))
             if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "sleep"]
    assert len(calls) == 1 and calls[0].lineno == _default_wait_line()


def _default_wait_line():
    for node in ast.walk(ast.parse(SOURCE)):
        if isinstance(node, ast.FunctionDef) and node.name == "_default_wait":
            return node.body[0].lineno
    raise AssertionError("no _default_wait")


def test_only_the_expected_modules_import_the_balancer():
    """PV-13 wired the balancer into the code agent (codeagent/adapters/openai_compat.py, `stream_leased`, which
    anthropic_native.py reuses). PV-14 wired the rest of the call path (utils/llm_client.py). PV-15 added the two
    read-only callers of `is_blocked`: eo/panel.py (_is_cooling_down) and eo/quota_sentinel.py (the snapshot's
    `cooling_down`). PV-16 added the read-only stats route (api/routes/system.py, `snapshot`). Nothing else may
    take a lease or read balancer state."""
    importers = []
    for path in sorted(BACKEND.rglob("*.py")):
        rel = path.relative_to(BACKEND)
        if rel.parts[0] == "tests" or {"node_modules", "venv", ".venv", "__pycache__"} & set(rel.parts):
            continue
        if rel.as_posix() == "utils/key_balancer.py":
            continue
        try:
            names = _imports(path.read_text(encoding="utf-8"))
        except (SyntaxError, UnicodeDecodeError):
            continue
        if {"utils.key_balancer", "key_balancer"} & names:
            importers.append(rel.as_posix())
    assert importers == [
        "api/routes/system.py",
        "codeagent/adapters/openai_compat.py",
        "eo/panel.py",
        "eo/quota_sentinel.py",
        "utils/llm_client.py",
    ]
