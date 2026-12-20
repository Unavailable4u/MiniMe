"""
tests/manual/test_groq.py — moved from tests/test_groq.py (B1 manual-tier
migration). Hits the real Groq API with the first key of the groq-120b pool
(PROD_GROQ_120B_KEY_<n>, or DEV_GROQ_API_KEY with MINIME_USE_DEV_KEYS=1); not
run in CI (see pytest.ini's `manual` marker and this package's conftest.py for
why fake_bus is disabled here). PV-17: it used to read the retired GROQ_API_KEY.
"""
import pytest
from dotenv import load_dotenv
from groq import Groq

from eo import model_catalog

load_dotenv()

pytestmark = pytest.mark.manual

POOL = "groq-120b"


def _first_key_env():
    names = model_catalog.pool_keys(POOL)
    return names[0] if names else None


@pytest.mark.skipif(not _first_key_env(), reason="no groq-120b key set (PROD_GROQ_120B_KEY_<n>)")
def test_groq_chat_completion():
    api_key = model_catalog.api_key(_first_key_env())
    client = Groq(api_key=api_key)
    response = client.chat.completions.create(
        model=model_catalog.MODELS["gpt-oss-120b"]["id"],
        messages=[{"role": "user", "content": "Say hello in exactly 5 words."}],
    )
    content = response.choices[0].message.content
    assert content, "expected non-empty response content"
    print("Response:", content)
