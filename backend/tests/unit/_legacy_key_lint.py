import ast
import pathlib
import re

LEGACY = re.compile(
    r"(MISTRAL|HUGGINGFACE|OPENROUTER|CLOUDFLARE|CEREBRAS)_(API_KEY|ACCOUNT_ID)"
    r"|(?<![A-Z_])GROQ_API_KEY(_\d+)?(?![A-Z_])|(?<![A-Z_])GEMINI_API_KEY(_\d+)?(?![A-Z_])|(?<![A-Z_])ANTHROPIC_API_KEY(?![A-Z_])"
    r"|EO_INSPECTOR_GROQ_KEY|EO_PANEL_|CF_SCANNER_|SGA_GROQ|GROQ_RESERVE|OPENROUTER_RESERVE"
    r"|TAVILY|EXA_API_KEY|BRAVE_API_KEY|DIGIKEY")

# The names a file may use as code, by file path (a suffix of the path, so the lint
# also works on a copy under another root). A value is a tuple of retired names, each
# of which must still be used in that file (PV-17: a stale entry fails the gate), or
# ALL_NAMES, the whole file (only the catalog itself, which writes the retired names
# down as patterns to recognise and refuse).
ALL_NAMES = "*"

ALLOWED_IN_FILE = {
    # The catalog names every retired key family in its own refusal patterns.
    "eo/model_catalog.py": ALL_NAMES,
    # PV-11d: agents/component_spec_lookup.py keeps its DigiKey and Mouser code (PD-9:
    # they are parts-catalog lookups, not LLM providers), so DIGIKEY is allowed in that
    # file. Every other retired name is still a hit there, and DIGIKEY is still a hit
    # in every other file but the one below.
    "agents/component_spec_lookup.py": ("DIGIKEY",),
    # PV-17: a one-off script that checks the fix to that file's DigiKey debug params.
    "scripts/test_digikey_debug_fix.py": ("DIGIKEY",),
    # PV-17, UNTIL PV-20: the web search and embedding providers are replaced in PV-20
    # (guide), so these still name Tavily, Exa and the Hugging Face keys.
    "utils/web_search.py": ("TAVILY", "EXA_API_KEY"),
    "utils/embedding.py": ("HUGGINGFACE_API_KEY",),
    "check_hf_embedding.py": ("HUGGINGFACE_API_KEY",),
    "scripts/embedding_parity.py": ("HUGGINGFACE_API_KEY",),
    # PV-17, UNTIL PV-18: the promptfoo eval providers read CI-scoped secrets under
    # their old names (.github/workflows/ci.yml, the promptfoo configs and its README
    # name them too); PV-18 moves the secrets and these two files together.
    "evals/promptfoo/providers/output_organizer_provider.py": ("GROQ_API_KEY",),
    "evals/promptfoo/providers/role_provider.py": (
        "GROQ_API_KEY", "OPENROUTER_API_KEY", "MISTRAL_API_KEY", "GEMINI_API_KEY",
    ),
}

# Directories whose files are not production code. Everything else under backend/ is
# scanned by the PV-17 gate (tests/unit/test_no_legacy_keys.py).
SKIPPED_DIRS = {"tests", "node_modules", "venv", ".venv", "__pycache__", ".git"}


def _allowed_names(path, table=None):
    posix = pathlib.Path(path).as_posix()
    for suffix, names in (ALLOWED_IN_FILE if table is None else table).items():
        if posix == suffix or posix.endswith("/" + suffix):
            return names
    return ()


def _is_hit(text, allowed):
    """A retired name in `text`, once the names this file may use are taken out."""
    if allowed == ALL_NAMES:
        return False
    for name in allowed:
        text = text.replace(name, "")
    return bool(LEGACY.search(text))


def code_hits(path, table=None, use_allowance=True):
    """(line, text) for every string literal (docstrings excepted) and identifier of
    the file that names a retired key, after the names the file may use are taken
    out. `use_allowance=False` returns every hit, allowed or not (the gate uses it to
    prove an allowlist entry is still needed)."""
    allowed = _allowed_names(path, table) if use_allowance else ()
    tree = ast.parse(pathlib.Path(path).read_text(encoding="utf-8"))
    docstrings = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            body = getattr(node, "body", [])
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant) \
                    and isinstance(body[0].value.value, str):
                docstrings.add(id(body[0].value))
    hits = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) \
                and id(node) not in docstrings and _is_hit(node.value, allowed):
            hits.append((node.lineno, node.value[:60]))
        elif isinstance(node, ast.Name) and _is_hit(node.id, allowed):
            hits.append((node.lineno, node.id))
    return hits


def production_files(root):
    """Every non-test .py file under `root`, as sorted posix paths relative to it."""
    root = pathlib.Path(root)
    found = []
    for path in root.rglob("*.py"):
        rel = path.relative_to(root)
        if SKIPPED_DIRS & set(rel.parts):
            continue
        found.append(rel.as_posix())
    return sorted(found)


def residue_report(root, table=None):
    """The PV-17 gate over `root` (backend/ in the real test). Returns
    {"offenders": {file: [(line, text)]}, "stale": [(file, name)]}:
      offenders  a file names a retired key as code and the allowlist does not allow it;
      stale      an allowlist entry that no longer earns its place: the file does not
                 exist, has no hit at all, or (for a list of names) has no hit that
                 uses one of the names.
    """
    table = ALLOWED_IN_FILE if table is None else table
    root = pathlib.Path(root)
    offenders = {}
    for rel in production_files(root):
        hits = code_hits(root / rel, table)
        if hits:
            offenders[rel] = hits
    stale = []
    for rel, names in sorted(table.items()):
        path = root / rel
        if not path.is_file():
            stale.append((rel, "(file missing)"))
            continue
        raw = code_hits(path, table, use_allowance=False)
        if names == ALL_NAMES:
            if not raw:
                stale.append((rel, ALL_NAMES))
            continue
        for name in names:
            if not any(name in text for _line, text in raw):
                stale.append((rel, name))
    return {"offenders": offenders, "stale": stale}
