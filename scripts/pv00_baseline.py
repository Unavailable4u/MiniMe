#!/usr/bin/env python3
"""PV-00 baseline for the provider consolidation (see PATCHES.md).

Runs every measurement PV-00 asks for, in one go, on any OS (no grep, wc,
awk or sed needed):

  1. Appendix A.1  line counts, time.sleep count, chain-builder / embed_text
                   caller counts, importers of rate_ledger, product_tier_map
                   and quota_sentinel.
  2. Appendix A.2  code-level count of the retired key names (the PV-11 lint).
  3. .env.example  how many retired key names are still listed.
  4. Secrets scan  working tree and full git history (PV-00 step 4).
  5. Test suite    exactly the command CI runs (tests/unit, tests/integration
                   and tests/static), with the failing and skipped tests listed
                   by name so they can be pasted into PATCHES.md.

Usage (from anywhere inside the repo):

    python scripts/pv00_baseline.py
    python scripts/pv00_baseline.py --out pv00_baseline.txt
    python scripts/pv00_baseline.py --skip-tests      # measurements only

It lives in the repo-root scripts/ folder on purpose: it names the retired keys
and the chain builders as strings, so inside backend/ it would be counted by the
very greps and lints it reports on (and would break the PV-20 final gates).
Re-run it after PV-20 and paste the output again (Appendix A).

Read-only: it never edits tracked files. The scan prints file:line and the
kind of key matched, never the matched text, so its output is safe to paste.
"""
from __future__ import annotations

import argparse
import ast
import datetime
import pathlib
import re
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET

# --------------------------------------------------------------------------
# Patterns (copied from the guide: PV-00 step 4, A.1, A.2, A.3)
# --------------------------------------------------------------------------

# One entry per key family so the report can say which kind of key matched
# without printing the key itself.
KEY_FAMILIES = {
    "groq": r"gsk_[A-Za-z0-9]{20,}",
    "google": r"AIza[0-9A-Za-z_-]{30,}",
    "anthropic": r"sk-ant-[A-Za-z0-9_-]{20,}",
    "openrouter": r"sk-or-[A-Za-z0-9_-]{20,}",
    "huggingface": r"hf_[A-Za-z0-9]{25,}",
    "tavily": r"tvly-[A-Za-z0-9_-]{15,}",
    "perplexity": r"pplx-[A-Za-z0-9]{20,}",
}
KEY_REGEX = "(" + "|".join(KEY_FAMILIES.values()) + ")"
# Mistral, Cloudflare and Exa keys have no fixed prefix: look for NAME=value.
ASSIGNMENT_REGEX = r"^(MISTRAL|CLOUDFLARE|OPENROUTER|EXA|DIGIKEY|MOUSER)_[A-Z_0-9]+=[A-Za-z0-9._-]{16,}"

LEGACY = re.compile(
    r"(MISTRAL|HUGGINGFACE|OPENROUTER|CLOUDFLARE|CEREBRAS)_(API_KEY|ACCOUNT_ID)"
    r"|(?<![A-Z_])GROQ_API_KEY(_\d+)?(?![A-Z_])|(?<![A-Z_])GEMINI_API_KEY(_\d+)?(?![A-Z_])|(?<![A-Z_])ANTHROPIC_API_KEY(?![A-Z_])"
    r"|EO_INSPECTOR_GROQ_KEY|EO_PANEL_|CF_SCANNER_|SGA_GROQ|GROQ_RESERVE|OPENROUTER_RESERVE"
    r"|TAVILY|EXA_API_KEY|BRAVE_API_KEY|DIGIKEY"
)
RETIRED_ENV = re.compile(
    r"^(GROQ_API_KEY(_\d+)?|GEMINI_API_KEY(_\d+)?|ANTHROPIC_API_KEY|MISTRAL_API_KEY(_\d+)?|OPENROUTER_.*|CLOUDFLARE_.*"
    r"|CF_SCANNER_.*|HUGGINGFACE_.*|TAVILY_.*|EXA_.*|BRAVE_.*|DIGIKEY_.*|EO_PANEL_.*|EO_INSPECTOR_.*|SGA_GROQ_.*|GROQ_RESERVE_.*)$"
)
CHAIN_BUILDERS = re.compile(
    r"build_fallback_chain|build_fallback_chain_excluding|chain_step_for|_build_fallback_chain|_chain_step_for"
)
IS_TEST_PATH = re.compile(r"/tests?/|test_")  # same filter the guide's grep -v uses

SIZED_FILES = [
    ".env.example",
    "utils/llm_client.py",
    "eo/registry.py",
    "eo/dynamic_chain.py",
    "agents/generic_worker.py",
    "utils/rate_ledger.py",
    "eo/quota_sentinel.py",
    "eo/concurrency_gate.py",
    "eo/worker_pool.py",
]

CI_TEST_TARGETS = ["tests/unit", "tests/integration", "tests/static"]

_out: list[str] = []


def say(text: str = "") -> None:
    print(text)
    _out.append(text)


def git(args: list[str], cwd: pathlib.Path, check: bool = True) -> str:
    proc = subprocess.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, encoding="utf-8", errors="replace"
    )
    if check and proc.returncode != 0:
        raise SystemExit(f"git {' '.join(args)} failed: {proc.stderr.strip()}")
    return proc.stdout


def read_text(path: pathlib.Path) -> str:
    return path.read_text(encoding="utf-8", errors="replace")


# --------------------------------------------------------------------------
# Sections
# --------------------------------------------------------------------------

def tracked_python(backend: pathlib.Path) -> list[str]:
    """Tracked .py files under backend/, as './relative/posix/paths'."""
    names = git(["ls-files", "--", "*.py"], backend).splitlines()
    return ["./" + n for n in names if n]


def section_repo(root: pathlib.Path) -> None:
    say("== Repo ==")
    say(f"date          : {datetime.date.today().isoformat()}")
    say(f"HEAD          : {git(['rev-parse', '--short', 'HEAD'], root).strip()}")
    say(f"HEAD message  : {git(['log', '-1', '--format=%ad %s', '--date=short'], root).strip()}")
    say(f"branch        : {git(['branch', '--show-current'], root).strip() or '(detached)'}")
    say(f"shallow clone : {git(['rev-parse', '--is-shallow-repository'], root).strip()}")
    say(f"python        : {sys.version.split()[0]}")
    dirty = git(["status", "--short", "--untracked-files=no"], root).strip()
    say(f"tracked files : {'unmodified' if not dirty else 'MODIFIED (uncommitted changes)'}")
    say()


def section_measurements(backend: pathlib.Path) -> None:
    say("== A.1 measurements ==")
    say("lines per file (wc -l):")
    for rel in SIZED_FILES:
        p = backend / rel
        n = p.read_bytes().count(b"\n") if p.exists() else None
        say(f"  {n if n is not None else 'MISSING':>6}  {rel}")

    llm = read_text(backend / "utils/llm_client.py").splitlines()
    sleeps = sum(1 for line in llm if re.search(r"time.sleep", line))
    say(f"time.sleep lines in utils/llm_client.py : {sleeps}")

    files = tracked_python(backend)
    texts = {f: read_text(backend / f[2:]) for f in files}
    nontest = [f for f in files if not IS_TEST_PATH.search(f)]

    chain = [f for f in nontest if CHAIN_BUILDERS.search(texts[f])]
    say(f"non-test files using the chain builders  : {len(chain)}")
    embed = [f for f in nontest if "embed_text" in texts[f]]
    say(f"non-test files using embed_text          : {len(embed)}")

    def lines_matching(pattern: re.Pattern, skip: set[str] = frozenset()):
        for f in nontest:
            if f in skip:
                continue
            for no, line in enumerate(texts[f].splitlines(), 1):
                if pattern.search(line):
                    yield f, no, line.strip()

    say("importers of rate_ledger (non-test):")
    hits = list(lines_matching(re.compile(r"(from|import) .*rate_ledger"), {"./utils/rate_ledger.py"}))
    for f, no, line in hits:
        say(f"  {f}:{no}: {line[:90]}")
    if not hits:
        say("  (none)")

    say("importers of product_tier_map (non-test):")
    hits = list(lines_matching(re.compile(r"product_tier_map"), {"./eo/product_tier_map.py"}))
    for f, no, line in hits:
        say(f"  {f}:{no}: {line[:90]}")
    if not hits:
        say("  (none)")

    say("quota_sentinel mentions per non-test file (lines):")
    counts: dict[str, int] = {}
    for f, _no, _line in lines_matching(re.compile(r"quota_sentinel")):
        counts[f] = counts.get(f, 0) + 1
    for f in sorted(counts):
        say(f"  {counts[f]:>3}  {f}")
    say()


def code_hits(source: str) -> list[tuple[int, str]]:
    """Retired key names used as code (string literal or identifier), not in docstrings."""
    tree = ast.parse(source)
    docstrings: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            body = getattr(node, "body", [])
            if (
                body
                and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
                and isinstance(body[0].value.value, str)
            ):
                docstrings.add(id(body[0].value))
    hits = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if id(node) not in docstrings and LEGACY.search(node.value):
                hits.append((node.lineno, node.value[:60]))
        elif isinstance(node, ast.Name) and LEGACY.search(node.id):
            hits.append((node.lineno, node.id))
    return hits


def section_legacy_lint(backend: pathlib.Path) -> None:
    say("== A.2 retired key names used as code (non-test .py under backend/) ==")
    rows = []
    for f in tracked_python(backend):
        if "/tests/" in f or "/node_modules/" in f or "/data/" in f:
            continue
        try:
            hits = code_hits(read_text(backend / f[2:]))
        except SyntaxError:
            continue
        if hits:
            rows.append((f[2:], len(hits)))
    say(f"{len(rows)} non-test files with code-level hits; {sum(c for _, c in rows)} hits")
    for f, c in rows:
        say(f"  {c:>4}  {f}")
    say()


def section_env(backend: pathlib.Path) -> None:
    say("== .env.example ==")
    names = re.findall(r"^([A-Z][A-Z0-9_]*)=", read_text(backend / ".env.example"), re.M)
    retired = [n for n in names if RETIRED_ENV.match(n)]
    say(f"names listed            : {len(names)}")
    say(f"retired names listed    : {len(retired)}   (the guide expects 106)")
    say()


def section_secrets(root: pathlib.Path) -> None:
    say("== Secrets scan (PV-00 step 4) ==")
    say("working tree (file:line and key family only; empty = clean):")
    proc = subprocess.run(
        ["git", "grep", "-nE", KEY_REGEX],
        cwd=str(root), capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    found = 0
    for raw in proc.stdout.splitlines():
        path, _, rest = raw.partition(":")
        lineno, _, content = rest.partition(":")
        family = next((k for k, rx in KEY_FAMILIES.items() if re.search(rx, content)), "?")
        say(f"  {path}:{lineno}  [{family}]")
        found += 1
    say(f"  -> {found} match(es)")

    shallow = git(["rev-parse", "--is-shallow-repository"], root).strip() == "true"
    if shallow:
        say("history: SKIPPED, this is a shallow clone, so history is not here.")
        say("         Run `git fetch --unshallow` and run this script again.")
        say()
        return
    say("history, key-shaped strings ever added (empty = clean):")
    out = git(["log", "--all", "--oneline", f"-G{KEY_REGEX}"], root).strip()
    say(out and "\n".join("  " + x for x in out.splitlines()) or "  (none)")
    say("history, NAME=value assignments (Mistral/Cloudflare/OpenRouter/Exa/DigiKey/Mouser):")
    out = git(["log", "--all", "--oneline", f"-G{ASSIGNMENT_REGEX}"], root).strip()
    say(out and "\n".join("  " + x for x in out.splitlines()) or "  (none)")
    say("history, .env files ever committed (anything except *.example):")
    out = git(
        ["log", "--all", "--diff-filter=A", "--name-only", "--format=", "--", "*.env", ".env", ".env.*"], root
    )
    names = sorted({n for n in out.splitlines() if n and not n.endswith(".example")})
    say("\n".join("  " + n for n in names) if names else "  (none)")
    say("If anything printed above: that key is leaked. Revoke it at the provider first, then continue.")
    say()


def run_suite(backend: pathlib.Path, targets: list[str]) -> dict:
    """Run pytest the way CI does and return counts plus failing/skipped test names."""
    with tempfile.TemporaryDirectory() as tmp:
        junit = pathlib.Path(tmp) / "backend-junit.xml"
        cmd = [sys.executable, "-m", "pytest", *targets, "-q", "-rs", "-p", "no:cacheprovider", f"--junitxml={junit}"]
        proc = subprocess.run(cmd, cwd=str(backend), capture_output=True, text=True, encoding="utf-8", errors="replace")
        result = {"exit": proc.returncode, "tail": "\n".join(proc.stdout.splitlines()[-8:]), "stderr": proc.stderr[-800:]}
        if not junit.exists():
            result["no_junit"] = True
            return result
        suite = ET.parse(junit).getroot()
        cases = list(suite.iter("testcase"))
        failed, skipped, xfailed = [], [], []
        for c in cases:
            name = f"{c.get('classname', '')}::{c.get('name', '')}"
            if c.find("failure") is not None or c.find("error") is not None:
                failed.append(name)
            elif c.find("skipped") is not None:
                skip = c.find("skipped")
                reason = (skip.get("message") or "").strip().splitlines()
                entry = f"{name}  [{reason[0][:80] if reason else ''}]"
                # pytest writes an expected failure (xfail) as a skipped case with this type.
                (xfailed if skip.get("type") == "pytest.xfail" else skipped).append(entry)
        result.update(
            total=len(cases), failed=sorted(failed), skipped=sorted(skipped), xfailed=sorted(xfailed),
            passed=len(cases) - len(failed) - len(skipped) - len(xfailed),
        )
        return result


def section_tests(backend: pathlib.Path) -> None:
    say("== Test suite (same command CI runs) ==")
    say("pytest " + " ".join(CI_TEST_TARGETS) + " -rs      (cwd: backend/)")
    say("Note: CI runs Python 3.11 and 3.12; the backend image uses 3.12. Run this on the same version you deploy.")
    res = run_suite(backend, CI_TEST_TARGETS)
    if res.get("no_junit"):
        say(f"pytest exited {res['exit']} without writing a report (collection or import failure). Last output:")
        say(res["tail"])
        say(res["stderr"])
        say("Fix the environment first: `pip install -r backend/requirements.txt`, then run this again.")
        say()
        return
    say(f"exit code : {res['exit']}")
    say(
        f"total     : {res['total']}   passed: {res['passed']}   failed/errors: {len(res['failed'])}"
        f"   skipped: {len(res['skipped'])}   xfailed: {len(res['xfailed'])}"
    )
    say("failing tests (record these names in PATCHES.md; no later patch may add to this list):")
    for n in res["failed"] or ["(none)"]:
        say(f"  {n}")
    say("skipped tests:")
    for n in res["skipped"] or ["(none)"]:
        say(f"  {n}")
    say("expected failures (xfail):")
    for n in res["xfailed"] or ["(none)"]:
        say(f"  {n}")
    say()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", help="also write the report to this file")
    ap.add_argument("--skip-tests", action="store_true", help="measurements and scans only")
    args = ap.parse_args()

    root = pathlib.Path(git(["rev-parse", "--show-toplevel"], pathlib.Path.cwd()).strip())
    backend = root / "backend"
    if not (backend / "eo").is_dir():
        raise SystemExit(f"{backend} does not look like the MiniMe backend")

    section_repo(root)
    section_measurements(backend)
    section_legacy_lint(backend)
    section_env(backend)
    section_secrets(root)
    if args.skip_tests:
        say("== Test suite == SKIPPED (--skip-tests)")
    else:
        section_tests(backend)

    if args.out:
        pathlib.Path(args.out).write_text("\n".join(_out) + "\n", encoding="utf-8")
        print(f"\n(report also written to {args.out})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
