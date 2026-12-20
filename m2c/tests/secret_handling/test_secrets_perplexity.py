"""
m2c/tests/secret_handling/test_secrets_perplexity.py -- PV-18: the Perplexity Search key is a known kind.

The generic tests in this directory already run the ``perplexity_key`` builder from secret_fakes.py through every
detector check; these few pin the kind name, the sentence for the refusal message, and what must NOT match.
Fakes are joined at run time (see secret_fakes.py) so gitleaks never sees a literal key here.
"""
from __future__ import annotations

from secret_fakes import _cat, leaked, make

from m2c.secrets.redact import KIND_TEXT, redact


def test_a_perplexity_key_is_replaced_by_a_marker_naming_its_kind():
    fake = make("perplexity_key", 5)
    out = redact(fake.text).text
    assert "[REDACTED:perplexity_key]" in out and not leaked(out, fake.secret)


def test_the_kind_has_a_sentence_for_the_refusal_message():
    assert KIND_TEXT["perplexity_key"] == "a Perplexity API key"


def test_a_short_prefix_and_a_word_that_only_contains_the_prefix_are_left_alone():
    short = _cat("pp", "lx-", "abc123")
    inside = "see the file mypplx-notes-about-search-engines-in-general.md"
    assert redact(short).text == short
    assert redact(inside).text == inside
