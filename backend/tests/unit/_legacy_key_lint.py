import ast
import pathlib
import re

LEGACY = re.compile(
    r"(MISTRAL|HUGGINGFACE|OPENROUTER|CLOUDFLARE|CEREBRAS)_(API_KEY|ACCOUNT_ID)"
    r"|(?<![A-Z_])GROQ_API_KEY(_\d+)?(?![A-Z_])|(?<![A-Z_])GEMINI_API_KEY(_\d+)?(?![A-Z_])|(?<![A-Z_])ANTHROPIC_API_KEY(?![A-Z_])"
    r"|EO_INSPECTOR_GROQ_KEY|EO_PANEL_|CF_SCANNER_|SGA_GROQ|GROQ_RESERVE|OPENROUTER_RESERVE"
    r"|TAVILY|EXA_API_KEY|BRAVE_API_KEY|DIGIKEY")

def code_hits(path):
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
                and id(node) not in docstrings and LEGACY.search(node.value):
            hits.append((node.lineno, node.value[:60]))
        elif isinstance(node, ast.Name) and LEGACY.search(node.id):
            hits.append((node.lineno, node.id))
    return hits
