"""
scripts/test_all_keys.py -- pings every key the app uses with one tiny request
each and prints one line per key NAME: `OK` or `FAIL <http status>`.

Run from backend/, with your venv active and .env already loaded:

    python scripts/test_all_keys.py

Optional filters:

    python scripts/test_all_keys.py --provider gemini
    python scripts/test_all_keys.py --provider perplexity
    python scripts/test_all_keys.py --key PROD_GEMINI_KEY_2
    python scripts/test_all_keys.py --key DEV_GROQ_API_KEY

Which keys (PV-18): every production key the four pools of eo/model_catalog.py
find in the environment (PROD_GROQ_120B_KEY_<n>, PROD_GROQ_20B_KEY_<n>,
PROD_GEMINI_KEY_<n>, PROD_ANTHROPIC_KEY_<n>; a new pool or number needs no change
here), plus PERPLEXITY_API_KEY, plus each pool's DEV_* key
(DEV_GROQ_API_KEY, DEV_GEMINI_API_KEY, DEV_ANTHROPIC_API_KEY) when it is set.
MINIME_USE_DEV_KEYS does not matter here: both kinds are always checked.

Output is names only. A line never shows a key's value, a prefix of it, or the
provider's error text; a failure shows the HTTP status, or the exception class
name when the call never got a status (a timeout, a DNS failure).

What it does NOT do: take a lease from the key balancer, touch its counters or
cooldowns, or go through utils/llm_client.py. It talks to each provider with
its raw SDK call, so a broken key shows up here even if the app's own fallback
chain would currently skip past it.
"""

import argparse
import os
import pathlib
import sys
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

# Load .env the same way the rest of the backend does, if python-dotenv
# is available. Harmless no-op if you already export vars another way.
try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

from eo import model_catalog  # noqa: E402  (after the path and .env set-up above)

TEST_PROMPT = "Reply with exactly one word: pong"
REQUEST_TIMEOUT = 20  # seconds: tiny request, should be fast if the key is healthy
PERPLEXITY = "perplexity"


def _model_id_for(pool):
    """The id of the first catalog model a pool serves (the model the ping asks)."""
    for spec in model_catalog.MODELS.values():
        if spec["pool"] == pool:
            return spec["id"]
    return None


def discover_keys():
    """(provider, key_env_name, pool) for every key to check, once per
    (provider, key name): the production keys of each pool, each pool's DEV_* key
    when set (DEV_GROQ_API_KEY serves two pools and is listed once), and
    PERPLEXITY_API_KEY when set (its pool is None)."""
    found = []
    seen = set()

    def add(provider, name, pool):
        if (provider, name) not in seen:
            seen.add((provider, name))
            found.append((provider, name, pool))

    # Production names regardless of MINIME_USE_DEV_KEYS (pool_keys would return
    # only the dev key when it is "1").
    prod_env = dict(os.environ, MINIME_USE_DEV_KEYS="0")
    for pool, spec in model_catalog.POOLS.items():
        for name in model_catalog.pool_keys(pool, prod_env):
            add(spec["provider"], name, pool)
        if model_catalog.api_key(spec["dev_key_env"]):
            add(spec["provider"], spec["dev_key_env"], pool)
    if model_catalog.api_key(model_catalog.PERPLEXITY_KEY_ENV):
        add(PERPLEXITY, model_catalog.PERPLEXITY_KEY_ENV, None)
    return sorted(found, key=lambda t: (t[0], t[1]))


def _failure(exc):
    """The HTTP status of an exception when it has one, else its class name.
    Never the message: a provider can echo part of the key in it."""
    status = getattr(exc, "status_code", None)
    if status is None:
        response = getattr(exc, "response", None)
        status = getattr(response, "status_code", None)
    return str(status) if status is not None else exc.__class__.__name__


def ping_openai_shaped(key_env, model, provider):
    """Groq (its own SDK) and Gemini (the openai SDK on its base URL): the same
    chat.completions.create shape."""
    key = os.environ[key_env].strip()
    try:
        if provider == "groq":
            from groq import Groq
            client = Groq(api_key=key, timeout=REQUEST_TIMEOUT)
        else:
            from openai import OpenAI
            client = OpenAI(api_key=key, base_url=model_catalog.PROVIDERS[provider]["base_url"],
                            timeout=REQUEST_TIMEOUT)
        client.chat.completions.create(
            model=model,
            max_tokens=16,
            messages=[{"role": "user", "content": TEST_PROMPT}],
        )
        return True, ""
    except Exception as exc:
        return False, _failure(exc)


def ping_anthropic(key_env, model):
    key = os.environ[key_env].strip()
    try:
        import anthropic
        client = anthropic.Anthropic(api_key=key, timeout=REQUEST_TIMEOUT)
        client.messages.create(
            model=model,
            max_tokens=16,
            messages=[{"role": "user", "content": TEST_PROMPT}],
        )
        return True, ""
    except Exception as exc:
        return False, _failure(exc)


def ping_perplexity(key_env):
    """One search for one result: the cheapest call the Search API takes."""
    key = os.environ[key_env].strip()
    try:
        import requests
        resp = requests.post(
            "https://api.perplexity.ai/search",
            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
            json={"query": "ping", "max_results": 1},
            timeout=REQUEST_TIMEOUT,
        )
        if resp.status_code == 200:
            return True, ""
        return False, str(resp.status_code)
    except Exception as exc:
        return False, _failure(exc)


def run_test(provider, key_env, pool):
    """(ok, failure) where failure is "" on success, else the HTTP status or the
    exception class name."""
    if provider == PERPLEXITY:
        return ping_perplexity(key_env)
    model = _model_id_for(pool)
    if model is None:
        return False, "NoModel"
    if provider == "anthropic":
        return ping_anthropic(key_env, model)
    if provider in ("groq", "gemini"):
        return ping_openai_shaped(key_env, model, provider)
    return False, "UnknownProvider"


def main():
    parser = argparse.ArgumentParser(description="Ping every configured key.")
    parser.add_argument("--provider", help="Only test this provider (groq/gemini/anthropic/perplexity)")
    parser.add_argument("--key", help="Only test this one key variable name")
    args = parser.parse_args()

    targets = discover_keys()
    if args.provider:
        targets = [t for t in targets if t[0] == args.provider.lower()]
    if args.key:
        targets = [t for t in targets if t[1] == args.key]

    if not targets:
        print("No matching keys found in the environment. Is .env loaded?")
        sys.exit(1)

    print(f"Testing {len(targets)} key(s)...\n")
    failed = 0
    for provider, key_env, pool in targets:
        sys.stdout.write(f"  {provider:10} {key_env:28} ... ")
        sys.stdout.flush()
        start = time.monotonic()
        ok, failure = run_test(provider, key_env, pool)
        elapsed_ms = int((time.monotonic() - start) * 1000)
        print(f"{'OK' if ok else 'FAIL ' + failure} ({elapsed_ms}ms)")
        if not ok:
            failed += 1

    print(f"\n{len(targets) - failed}/{len(targets)} keys OK.")
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    main()
