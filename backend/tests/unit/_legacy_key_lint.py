import ast
import pathlib
import re

LEGACY = re.compile(
    r"(MISTRAL|HUGGINGFACE|OPENROUTER|CLOUDFLARE|CEREBRAS)_(API_KEY|ACCOUNT_ID)"
    r"|(?<![A-Z_])GROQ_API_KEY(_\d+)?(?![A-Z_])|(?<![A-Z_])GEMINI_API_KEY(_\d+)?(?![A-Z_])|(?<![A-Z_])ANTHROPIC_API_KEY(?![A-Z_])"
    r"|EO_INSPECTOR_GROQ_KEY|EO_PANEL_|CF_SCANNER_|SGA_GROQ|GROQ_RESERVE|OPENROUTER_RESERVE"
    r"|TAVILY|EXA_API_KEY|BRAVE_API_KEY|DIGIKEY")

# PV-11d: agents/component_spec_lookup.py keeps its DigiKey and Mouser code (PD-9:
# they are parts-catalog lookups, not LLM providers), so DIGIKEY is allowed in that
# ONE file. Every other retired name is still a hit there, and DIGIKEY is still a hit
# in every other file. PV-17 carries the same exception for the key-name scan.
ALLOWED_IN_FILE = {
    "agents/component_spec_lookup.py": ("DIGIKEY",),
}


def _allowed_names(path):
    posix = pathlib.Path(path).as_posix()
    for suffix, names in ALLOWED_IN_FILE.items():
        if posix == suffix or posix.endswith("/" + suffix):
            return names
    return ()


def _is_hit(text, allowed):
    """A retired name in `text`, once the names this file may use are taken out."""
    for name in allowed:
        text = text.replace(name, "")
    return bool(LEGACY.search(text))


def code_hits(path):
    allowed = _allowed_names(path)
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
