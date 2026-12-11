"""
PV-04 parity gate: are the LOCAL embeddings interchangeable with the HuggingFace ones already stored in the
Upstash Vector index?  Run it BY HAND (needs one valid HUGGINGFACE_API_KEY, the model on disk or downloadable, and
for step 3 UPSTASH_VECTOR_REST_URL/TOKEN):

    python -m scripts.embedding_parity --texts texts.txt --queries queries.txt [--index] [--limit 200]

texts.txt / queries.txt: one text per line (blank lines skipped). Use ~200 REAL stored texts and ~20 REAL queries.

It prints (1) vector length and L2 norm of the OLD vectors for the first 5 texts -- this answers PV-04 step 1 (is
the old endpoint normalised? if the norms are far from 1.0, set EMBEDDING_NORMALIZE=0); (2) minimum and mean
cosine similarity old-vs-new per pair and the norm ratio; (3) with --index, the overlap of the top-5 neighbours the
REAL index returns for the old vs the new query vector; (4) what the old path does with an empty string; and
(5) local latency p50/p95 for one text and for a batch of 16.

GATE (engineering threshold from the guide; change it only with a reason written in PATCHES.md):
    min cosine >= 0.98, mean cosine >= 0.995, top-5 overlap >= 0.9.     Exit code 0 = pass, 1 = fail.
If it fails, do NOT switch EMBEDDING_BACKEND; re-embedding the index into a new namespace is a separate decision.
"""
import argparse
import math
import os
import statistics
import sys
import time

GATE_MIN_COS, GATE_MEAN_COS, GATE_OVERLAP = 0.98, 0.995, 0.9


def read_lines(path, limit=None):
    with open(path, encoding="utf-8") as fh:
        lines = [ln.strip() for ln in fh if ln.strip()]
    return lines[:limit] if limit else lines


def norm(v):
    return math.sqrt(sum(x * x for x in v))


def cosine(a, b):
    na, nb = norm(a), norm(b)
    return sum(x * y for x, y in zip(a, b)) / (na * nb) if na and nb else 0.0


def pct(values, q):
    values = sorted(values)
    return values[min(len(values) - 1, int(round(q * (len(values) - 1))))]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--texts", required=True)
    ap.add_argument("--queries", required=True)
    ap.add_argument("--limit", type=int, default=200)
    ap.add_argument("--index", action="store_true", help="also compare top-5 neighbours from the real Upstash index")
    args = ap.parse_args(argv)

    from dotenv import load_dotenv
    load_dotenv()
    from utils import embedding as emb

    texts, queries = read_lines(args.texts, args.limit), read_lines(args.queries, 20)
    key = os.getenv("HUGGINGFACE_API_KEY")
    if not key:
        print("HUGGINGFACE_API_KEY is not set: the OLD vectors cannot be computed.")
        return 1

    def old(t):
        os.environ["EMBEDDING_BACKEND"] = "hf"
        return emb.embed_text(t)

    def new_batch(ts):
        return emb._local_embed(ts)

    print(f"model={emb.EMBEDDING_MODEL} revision={emb.EMBEDDING_REVISION} normalize_local={emb._normalize_enabled()}")
    old_vecs = [old(t) for t in texts]
    new_vecs = new_batch(texts)
    print("\n[1] OLD endpoint vectors (first 5):")
    for v in old_vecs[:5]:
        print(f"    length={len(v)}  L2 norm={norm(v):.4f}")

    cos = [cosine(a, b) for a, b in zip(old_vecs, new_vecs)]
    ratios = [norm(b) / norm(a) for a, b in zip(old_vecs, new_vecs) if norm(a)]
    print(f"\n[2] old vs new over {len(cos)} texts: min cosine={min(cos):.5f}  mean cosine={statistics.mean(cos):.5f}  "
          f"norm ratio new/old: min={min(ratios):.3f} mean={statistics.mean(ratios):.3f} max={max(ratios):.3f}")

    overlap = None
    if args.index:
        from memory.bus import vector_index
        idx, shares = vector_index(), []
        for q in queries:
            got = []
            for vec in (old(q), new_batch([q])[0]):
                res = idx.query(vector=vec, top_k=5, include_metadata=False)
                got.append({r.id for r in res})
            shares.append(len(got[0] & got[1]) / max(len(got[0]), 1))
        overlap = statistics.mean(shares)
        print(f"\n[3] top-5 overlap from the real index over {len(shares)} queries: mean={overlap:.3f} min={min(shares):.2f}")
    else:
        print("\n[3] skipped (no --index): the gate cannot pass without it")

    try:
        v = old("")
        print(f"\n[4] old path with an empty string: returned a vector of length {len(v)}, norm {norm(v):.4f}")
    except Exception as exc:  # noqa: BLE001
        print(f"\n[4] old path with an empty string RAISED {type(exc).__name__}: {str(exc)[:120]}")

    def timed(fn, n=20):
        out = []
        for _ in range(n):
            t0 = time.perf_counter()
            fn()
            out.append((time.perf_counter() - t0) * 1000)
        return pct(out, 0.5), pct(out, 0.95)

    one, batch16 = texts[0], (texts * 16)[:16]
    new_batch([one])  # warm-up (model load)
    p50a, p95a = timed(lambda: new_batch([one]))
    p50b, p95b = timed(lambda: new_batch(batch16), 10)
    print(f"\n[5] local latency ms: one text p50={p50a:.0f} p95={p95a:.0f}; batch of 16 p50={p50b:.0f} p95={p95b:.0f}")

    ok = min(cos) >= GATE_MIN_COS and statistics.mean(cos) >= GATE_MEAN_COS and overlap is not None and overlap >= GATE_OVERLAP
    print("\nGATE:", "PASS" if ok else "FAIL", f"(min>={GATE_MIN_COS}, mean>={GATE_MEAN_COS}, overlap>={GATE_OVERLAP})")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
