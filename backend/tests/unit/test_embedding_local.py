"""PV-04: utils/embedding.py local backend. A fake tokenizer/model stands in for torch + transformers, so these run
without a model on disk; the real-model comparison is scripts/embedding_parity.py."""
import contextlib
import pathlib
import re
import subprocess
import sys
import zlib
from types import SimpleNamespace as NS

import numpy as np
import pytest

from utils import embedding as emb

DIM = 384


class _T:
    """Minimal tensor: .detach().cpu().numpy()."""

    def __init__(self, a):
        self.a = a

    def detach(self):
        return self

    def cpu(self):
        return self

    def numpy(self):
        return self.a


def _vec(word):
    return np.random.default_rng(zlib.crc32(word.encode())).normal(size=DIM).astype("float32")


class FakeTokenizer:
    def __init__(self):
        self.calls = []

    def __call__(self, texts, padding, truncation, max_length, return_tensors):
        self.calls.append(dict(truncation=truncation, max_length=max_length, padding=padding))
        toks = [(["[CLS]"] + t.split() + ["[SEP]"])[:max_length] for t in texts]
        width = max(len(t) for t in toks)
        ids = np.zeros((len(toks), width, 1), dtype=object)
        mask = np.zeros((len(toks), width), dtype="int64")
        for i, t in enumerate(toks):
            for j, w in enumerate(t):
                ids[i, j, 0] = w
                mask[i, j] = 1
        return {"input_ids": ids, "attention_mask": _T(mask)}


class FakeModel:
    def __call__(self, input_ids, attention_mask):
        ids, mask = input_ids, attention_mask.numpy()
        hidden = np.full((ids.shape[0], ids.shape[1], DIM), 1e3, dtype="float32")   # padding rows = huge junk
        for i in range(ids.shape[0]):
            for j in range(ids.shape[1]):
                if mask[i, j]:
                    hidden[i, j] = _vec(ids[i, j, 0])
        return NS(last_hidden_state=_T(hidden))


@pytest.fixture
def local(monkeypatch):
    tok = FakeTokenizer()
    fake_torch = NS(inference_mode=lambda: contextlib.nullcontext())
    monkeypatch.setenv("EMBEDDING_BACKEND", "local")
    monkeypatch.delenv("EMBEDDING_NORMALIZE", raising=False)
    monkeypatch.delenv("HUGGINGFACE_API_KEY", raising=False)
    monkeypatch.setattr(emb, "_load_local", lambda: (tok, FakeModel(), fake_torch))
    return tok


def test_shape_unit_norm_and_determinism(local):
    a, b = emb._local_embed(["hello world"])[0], emb._local_embed(["hello world"])[0]
    assert len(a) == DIM and a == b
    assert abs(np.linalg.norm(a) - 1.0) < 1e-6


def test_batch_equals_single_and_padding_is_masked(local):
    texts = ["short", "a much longer text with many more words in it", "mid length text"]
    batch = emb._local_embed(texts)
    for t, row in zip(texts, batch):
        np.testing.assert_allclose(row, emb._local_embed([t])[0], atol=1e-6)


def test_normalisation_can_be_switched_off(local, monkeypatch):
    monkeypatch.setenv("EMBEDDING_NORMALIZE", "0")
    assert abs(np.linalg.norm(emb._local_embed(["x y z"])[0]) - 1.0) > 0.01


def test_long_text_is_truncated_not_an_error(local):
    out = emb.embed_text("word " * 5000)
    assert len(out) == DIM
    assert local.calls[-1] == dict(truncation=True, max_length=256, padding=True)


def test_empty_string_gets_a_vector(local):
    assert len(emb.embed_text("")) == DIM


def test_local_ignores_key_env_and_needs_no_key(local):
    assert emb.embed_text("hi", key_env="NOPE_NOT_SET") == emb._local_embed(["hi"])[0]


def test_fallback_returns_the_tuple_shape(local):
    vec, who = emb.embed_text_with_fallback("hi")
    assert who == "local" and len(vec) == DIM


@pytest.mark.parametrize("value", [None, "", "local", "LOCAL", "bogus", "locall"])
def test_everything_but_hf_is_the_local_path_since_pv18(monkeypatch, value):
    if value is None:
        monkeypatch.delenv("EMBEDDING_BACKEND", raising=False)
    else:
        monkeypatch.setenv("EMBEDDING_BACKEND", value)
    assert emb._backend() == "local"


@pytest.mark.parametrize("value", ["hf", "HF", " hf "])
def test_hf_is_the_rollback_and_must_be_asked_for(monkeypatch, value):
    monkeypatch.setenv("EMBEDDING_BACKEND", value)
    assert emb._backend() == "hf"


def test_hf_backend_still_uses_the_old_http_path(monkeypatch):
    monkeypatch.setenv("EMBEDDING_BACKEND", "hf")
    monkeypatch.setenv("HUGGINGFACE_API_KEY", "k")
    seen = {}

    def fake_post(url, headers, json, timeout):
        seen.update(url=url, headers=headers, json=json)
        return NS(raise_for_status=lambda: None, json=lambda: [[1.0, 3.0], [3.0, 5.0]])   # unpooled -> mean-pooled

    monkeypatch.setattr(emb.requests, "post", fake_post)
    assert emb.embed_text("hi") == [2.0, 4.0]
    assert seen["headers"] == {"Authorization": "Bearer k"} and "feature-extraction" in seen["url"]
    monkeypatch.delenv("HUGGINGFACE_API_KEY")
    with pytest.raises(RuntimeError):
        emb.embed_text("hi")


def test_importing_the_module_does_not_import_torch():
    code = "import sys, utils.embedding; assert 'torch' not in sys.modules and 'transformers' not in sys.modules"
    root = pathlib.Path(__file__).resolve().parents[2]
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr[-400:]


def test_dockerfile_bakes_the_same_pinned_revision():
    text = (pathlib.Path(__file__).resolve().parents[3] / "backend.Dockerfile").read_text(encoding="utf-8")
    m = re.search(r"ARG EMBEDDING_REVISION=(\w+)", text)
    assert m and m.group(1) == emb.EMBEDDING_REVISION != "main"
    assert "snapshot_download" in text and "model.safetensors" in text and "EMBEDDING_OFFLINE=1" in text
