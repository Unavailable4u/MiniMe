"""
tests/integration/test_reliability_overhaul_gate.py: the Phase 4 acceptance test
(reliability_overhaul_plan.md, Patch E), reworked in PV-15 (13a).

It replays the incident-log scenario: 7 concurrent part_price_finder workers
racing for a small pool of accounts. It used to prove that no account's
free-tier LEDGER budget was ever exceeded; the ledger (utils/rate_ledger.py) and
the gate's reservations are gone. Capacity is now the key balancer's job
(utils/key_balancer.py, tested in tests/unit/test_key_balancer.py): a call leases
a key and waits for a free one for a bounded time.

What this file still proves, end to end:

  * test_run_gated_completes_the_incident_batch: 7 GatedTasks (two accounts'
    worth of steps) all complete, in task order, and none is lost or dropped;
  * test_populate_prices_seven_parts_all_complete: agents/hardware_speccer.py's
    _populate_prices() with 7 parts and 2 workers prices every part exactly once
    through the real run_gated(), mocking only the account selection, the chain
    construction and the pricing I/O around it.
"""
import threading
import time

from eo.concurrency_gate import GatedTask, run_gated


def _incident_steps(n_accounts: int = 2):
    """7 workers spread round-robin over a small pool of accounts (fewer than 7)."""
    return [
        {"provider": "groq", "key_env": f"PROD_GROQ_120B_KEY_{i % n_accounts + 1}", "model": "openai/gpt-oss-120b"}
        for i in range(7)
    ]


def test_run_gated_completes_the_incident_batch():
    steps = _incident_steps(n_accounts=2)
    completed = []
    completed_lock = threading.Lock()

    def _make_call(i):
        def _call():
            time.sleep(0.02)  # a short LLM round trip
            with completed_lock:
                completed.append(i)
            return f"result-{i}"
        return _call

    tasks = [GatedTask(_make_call(i), step=steps[i], label=f"part_price_finder_{i}") for i in range(7)]
    futures = run_gated(tasks, session_id="test-session")
    results = [f.result(timeout=10) for f in futures]

    assert results == [f"result-{i}" for i in range(7)]
    assert sorted(completed) == list(range(7))


def test_populate_prices_seven_parts_all_complete(monkeypatch):
    from agents import hardware_speccer, part_price_finder
    from eo import dynamic_chain, worker_pool

    key_envs = ["PROD_GROQ_120B_KEY_1", "PROD_GROQ_120B_KEY_2"]

    def _fake_select_workers(role_tag, worker_count, session_id=None, agent_name=None):
        return key_envs[:worker_count]

    def _fake_chain_step_for(agent_key):
        return {"provider": "groq", "key_env": agent_key, "model": "openai/gpt-oss-120b"}

    def _fake_build_fallback_chain_excluding(role, exclude_keys, quota_status=None):
        return []  # no extra fallback steps needed for this test

    call_log = []
    call_log_lock = threading.Lock()

    def _fake_find_price(part_name, force_refresh=False, chain_override=None,
                         agent_name="part_price_finder"):
        time.sleep(0.02)  # a short LLM / web-search round trip
        with call_log_lock:
            call_log.append(part_name)
        return {
            "part_name": part_name,
            "listings": [{"price_bdt": 100, "vendor": "MockVendor", "url": "https://example.test"}],
            "checked_at": "2026-08-23T00:00:00Z",
        }

    monkeypatch.setattr(worker_pool, "_select_workers", _fake_select_workers)
    monkeypatch.setattr(dynamic_chain, "chain_step_for", _fake_chain_step_for)
    monkeypatch.setattr(dynamic_chain, "build_fallback_chain_excluding", _fake_build_fallback_chain_excluding)
    monkeypatch.setattr(part_price_finder, "find_price", _fake_find_price)

    parts = [{"name": f"Part {i}"} for i in range(7)]
    result = hardware_speccer._populate_prices(parts, session_id="test-session")

    assert len(result) == 7
    assert sorted(call_log) == sorted(p["name"] for p in parts)
    for part in result:
        assert part["estimated_price_bdt"] == 100
        assert part["vendor_name"] == "MockVendor"
