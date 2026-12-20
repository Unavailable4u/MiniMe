"""
scripts/test_all_keys.py -- pings every provider key the model catalog knows with
one small request each, and prints a pass/fail table.

Run from backend/, with your venv active and .env already loaded:

    python scripts/test_all_keys.py

Optional filters:

    python scripts/test_all_keys.py --provider gemini
    python scripts/test_all_keys.py --key PROD_GEMINI_KEY_2

Which keys: the ones eo/model_catalog.py's key pools find in the environment
(PROD_GROQ_120B_KEY_<n>, PROD_GROQ_20B_KEY_<n>, PROD_GEMINI_KEY_<n>,
PROD_ANTHROPIC_KEY_<n>), or, with MINIME_USE_DEV_KEYS=1, each pool's one DEV_*
key. A new pool or key number needs no change here. Names only are printed,
never a key's value.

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
REQUEST_TIMEOUT = 20  # seconds: small prompt, should be fast if the key is healthy


def _model_id_for(pool):
    """The id of the first catalog model a pool serves (the model the ping asks)."""
    for spec in model_catalog.MODELS.values():
        if spec["pool"] == pool:
            return spec["id"]
    return None


def discover_keys():
    """(provider, key_env_name, pool) for every configured key of every pool, once
    per (provider, key name): in dev mode two pools share one key."""
    found = []
    seen = set()
    for pool, spec in model_catalog.POOLS.items():
        for key_env in model_catalog.pool_keys(pool):
            if (spec["provider"], key_env) in seen:
                continue
            seen.add((spec["provider"], key_env))
            found.append((spec["provider"], key_env, pool))
    return sorted(found, key=lambda t: (t[0], t[1]))


def ping_openai_shaped(key_env, model, provider):
    """Groq (its own SDK) and Gemini (the openai SDK on its base URL): the same
    chat.completions.create shape."""
    key = os.environ[key_env]
    try:
        if provider == "groq":
            from groq import Groq
            client = Groq(api_key=key, timeout=REQUEST_TIMEOUT)
        else:
            from openai import OpenAI
            client = OpenAI(api_key=key, base_url=model_catalog.PROVIDERS[provider]["base_url"],
                            timeout=REQUEST_TIMEOUT)
        response = client.chat.completions.create(
            model=model,
            messages=[
                {"role": "system", "content": "You are a health-check probe."},
                {"role": "user", "content": TEST_PROMPT},
            ],
        )
        text = (response.choices[0].message.content or "").strip()
        return True, text[:60]
    except Exception as exc:
        return False, f"{exc.__class__.__name__}: {exc}"


def ping_anthropic(key_env, model):
    key = os.environ[key_env]
    try:
        import anthropic
        client = anthropic.Anthropic(api_key=key, timeout=REQUEST_TIMEOUT)
        response = client.messages.create(
            model=model,
            max_tokens=16,
            system="You are a health-check probe.",
            messages=[{"role": "user", "content": TEST_PROMPT}],
        )
        text = "".join(getattr(block, "text", "") for block in response.content).strip()
        return True, text[:60]
    except Exception as exc:
        return False, f"{exc.__class__.__name__}: {exc}"


def run_test(provider, key_env, pool):
    model = _model_id_for(pool)
    if model is None:
        return False, f"no catalog model for pool {pool}"
    if provider == "anthropic":
        return ping_anthropic(key_env, model)
    if provider in ("groq", "gemini"):
        return ping_openai_shaped(key_env, model, provider)
    return False, "unknown provider"


def main():
    parser = argparse.ArgumentParser(description="Ping every configured provider key.")
    parser.add_argument("--provider", help="Only test this provider (groq/gemini/anthropic)")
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
    results = []
    for provider, key_env, pool in targets:
        sys.stdout.write(f"  {provider:10} {key_env:28} ... ")
        sys.stdout.flush()
        start = time.monotonic()
        ok, detail = run_test(provider, key_env, pool)
        elapsed_ms = int((time.monotonic() - start) * 1000)
        print(f"{'OK' if ok else 'FAIL'} ({elapsed_ms}ms) - {detail}")
        results.append((provider, key_env, ok, detail))

    failed = [r for r in results if not r[2]]
    print(f"\n{len(results) - len(failed)}/{len(results)} keys OK.")
    if failed:
        print("\nFailed keys:")
        for provider, key_env, _, detail in failed:
            print(f"  [{provider}] {key_env} - {detail}")
        sys.exit(1)


if __name__ == "__main__":
    main()
