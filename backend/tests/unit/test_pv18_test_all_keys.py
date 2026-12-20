"""PV-18: scripts/test_all_keys.py, the go-live key check.

It must find every production key of the four pools, the three DEV_* keys and the Perplexity key; print
`OK` or `FAIL <status>` per key NAME; and never print a value, a prefix of one, or provider error text.
No network: the ping functions are replaced. The `dotenv` module is stubbed so that importing the script
does not load a developer's real .env into the test process.
"""
import importlib.util
import os
import sys
import types
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "test_all_keys.py"

# Opaque fixture strings, not shaped like a real key.
VALUE_A = "fixture-value-aaaa-1111"
VALUE_B = "fixture-value-bbbb-2222"
VALUE_C = "fixture-value-cccc-3333"


@pytest.fixture
def script(monkeypatch):
    fake_dotenv = types.ModuleType("dotenv")
    fake_dotenv.load_dotenv = lambda *a, **k: False
    monkeypatch.setitem(sys.modules, "dotenv", fake_dotenv)
    spec = importlib.util.spec_from_file_location("test_all_keys_under_test", _SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _env(monkeypatch, **values):
    monkeypatch.setattr(os, "environ", dict(values))


def test_every_prod_key_the_dev_keys_and_perplexity_are_found_once(script, monkeypatch):
    _env(monkeypatch, PROD_GROQ_120B_KEY_1=VALUE_A, PROD_GROQ_120B_KEY_2=VALUE_B, PROD_GROQ_20B_KEY_1=VALUE_A,
         PROD_GEMINI_KEY_1=VALUE_A, PROD_ANTHROPIC_KEY_1=VALUE_A, DEV_GROQ_API_KEY=VALUE_B,
         DEV_GEMINI_API_KEY=VALUE_B, DEV_ANTHROPIC_API_KEY=VALUE_C, PERPLEXITY_API_KEY=VALUE_C)
    found = [(provider, name) for provider, name, _pool in script.discover_keys()]
    assert found == [
        ("anthropic", "DEV_ANTHROPIC_API_KEY"), ("anthropic", "PROD_ANTHROPIC_KEY_1"),
        ("gemini", "DEV_GEMINI_API_KEY"), ("gemini", "PROD_GEMINI_KEY_1"),
        ("groq", "DEV_GROQ_API_KEY"), ("groq", "PROD_GROQ_120B_KEY_1"), ("groq", "PROD_GROQ_120B_KEY_2"),
        ("groq", "PROD_GROQ_20B_KEY_1"),
        ("perplexity", "PERPLEXITY_API_KEY"),
    ]


def test_dev_mode_does_not_hide_the_production_keys(script, monkeypatch):
    _env(monkeypatch, MINIME_USE_DEV_KEYS="1", PROD_GEMINI_KEY_1=VALUE_A, DEV_GEMINI_API_KEY=VALUE_B)
    names = [name for _provider, name, _pool in script.discover_keys()]
    assert names == ["DEV_GEMINI_API_KEY", "PROD_GEMINI_KEY_1"]


def test_unset_and_blank_keys_are_not_listed(script, monkeypatch):
    _env(monkeypatch, PROD_GROQ_120B_KEY_1="  ", DEV_GROQ_API_KEY="", PERPLEXITY_API_KEY="")
    assert script.discover_keys() == []


def test_a_failure_shows_the_status_or_the_class_name_and_never_the_message(script):
    class WithStatus(Exception):
        status_code = 401

    class Plain(Exception):
        pass

    assert script._failure(WithStatus(f"bad key {VALUE_A}")) == "401"
    assert script._failure(Plain(f"bad key {VALUE_A}")) == "Plain"
    assert VALUE_A not in script._failure(Plain(f"bad key {VALUE_A}"))


def test_the_report_has_one_ok_or_fail_line_per_key_name_and_no_value(script, monkeypatch, capsys):
    _env(monkeypatch, PROD_GEMINI_KEY_1=VALUE_A, DEV_GROQ_API_KEY=VALUE_B, PERPLEXITY_API_KEY=VALUE_C)
    outcomes = {"PROD_GEMINI_KEY_1": (True, ""), "DEV_GROQ_API_KEY": (False, "429"),
                "PERPLEXITY_API_KEY": (False, "ConnectTimeout")}
    monkeypatch.setattr(script, "run_test", lambda provider, name, pool: outcomes[name])
    monkeypatch.setattr(sys, "argv", ["test_all_keys.py"])
    with pytest.raises(SystemExit) as caught:
        script.main()
    assert caught.value.code == 1
    out = capsys.readouterr().out
    assert "PROD_GEMINI_KEY_1" in out and "OK" in out
    assert "FAIL 429" in out and "FAIL ConnectTimeout" in out
    for value in (VALUE_A, VALUE_B, VALUE_C, VALUE_A[:6]):
        assert value not in out
    assert "1/3 keys OK." in out


def test_the_provider_and_key_filters_still_work(script, monkeypatch, capsys):
    _env(monkeypatch, PROD_GEMINI_KEY_1=VALUE_A, DEV_GROQ_API_KEY=VALUE_B, PERPLEXITY_API_KEY=VALUE_C)
    monkeypatch.setattr(script, "run_test", lambda provider, name, pool: (True, ""))
    monkeypatch.setattr(sys, "argv", ["test_all_keys.py", "--provider", "perplexity"])
    script.main()
    out = capsys.readouterr().out
    assert "PERPLEXITY_API_KEY" in out and "DEV_GROQ_API_KEY" not in out and "1/1 keys OK." in out
