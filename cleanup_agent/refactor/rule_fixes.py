"""Deterministic, low-risk fixes that need no AI: removing unused imports.

Each fix rewrites only the import statement itself; everything else in the
file is untouched.
"""
from __future__ import annotations

import ast
import re

from ..analysis.cfamily import strip_code
from ..models import Issue
from ..textutil import indent_of, line_slice, split_lines


def python_unused_import_fix(text: str, issue: Issue) -> tuple[str, str] | None:
    """Return (original_block, replacement_block) for the import statement."""
    lines = split_lines(text)
    tree = ast.parse(text)
    unused = set(issue.symbol.split(","))
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)) and node.lineno == issue.line:
            break
    else:
        return None
    original = line_slice(lines, node.lineno, node.end_lineno)
    first = lines[node.lineno - 1]
    # Only touch statements that sit alone on their lines (no ';' sharing, no trailing comments we'd lose)
    stmt_src = ast.get_source_segment(text, node) or ""
    if original.strip() != stmt_src.strip() or "#" in original:
        return None
    # same key the analyzer used when recording issue.symbol
    keep = [a for a in node.names if (a.asname or a.name) not in unused]
    if len(keep) == len(node.names):
        return None
    if not keep:
        return original, ""
    new_node = ast.ImportFrom(module=node.module, names=keep, level=node.level) if isinstance(node, ast.ImportFrom) else ast.Import(names=keep)
    rebuilt = indent_of(first) + ast.unparse(new_node) + "\n"
    return original, rebuilt


def cfamily_unused_import_fix(text: str, lang: str, issue: Issue) -> tuple[str, str] | None:
    lines = split_lines(text)
    original = line_slice(lines, issue.line, issue.end_line)
    unused = set(issue.symbol.split(","))
    if lang in ("java", "php"):
        # one import per statement: delete the line(s)
        if len(unused) != 1 or original.count(";") != 1:
            return None
        return original, ""
    stripped = strip_code(original, lang)
    if stripped.count(";") > 1:
        return None
    m = re.match(
        r"(?P<indent>[ \t]*)import\s+(?P<type>type\s+)?(?P<spec>[\s\S]*?)\s+from\s*(?P<src>['\"][^'\"]*['\"])\s*(?P<semi>;?)\s*$",
        original,
    )
    if not m:
        return None
    spec = m.group("spec")
    default = None
    namespace = None
    named: list[str] = []
    brace = re.search(r"\{([^}]*)\}", spec)
    rest = spec
    if brace:
        named = [p.strip() for p in brace.group(1).split(",") if p.strip()]
        rest = spec[:brace.start()] + spec[brace.end():]
    ns = re.search(r"\*\s*as\s+([A-Za-z_$][\w$]*)", rest)
    if ns:
        namespace = ns.group(1)
        rest = rest[:ns.start()] + rest[ns.end():]
    rest = rest.strip().strip(",").strip()
    if rest:
        default = rest

    def bound(spec_part: str) -> str:
        return re.split(r"\s+as\s+", re.sub(r"^type\s+", "", spec_part))[-1].strip()

    named_keep = [p for p in named if bound(p) not in unused]
    default_keep = default if default and default not in unused else None
    ns_keep = namespace if namespace and namespace not in unused else None
    if not (named_keep or default_keep or ns_keep):
        return original, ""
    parts = []
    if default_keep:
        parts.append(default_keep)
    if ns_keep:
        parts.append(f"* as {ns_keep}")
    if named_keep:
        parts.append("{ " + ", ".join(named_keep) + " }")
    rebuilt = f"{m.group('indent')}import {m.group('type') or ''}{', '.join(parts)} from {m.group('src')}{m.group('semi')}\n"
    if rebuilt == original:
        return None
    return original, rebuilt


def build_rule_fix(text: str, lang: str, issue: Issue) -> tuple[str, str] | None:
    if issue.category != "unused_import" or not issue.fixable or not issue.symbol:
        return None
    try:
        if lang == "python":
            return python_unused_import_fix(text, issue)
        return cfamily_unused_import_fix(text, lang, issue)
    except (SyntaxError, ValueError):
        return None
