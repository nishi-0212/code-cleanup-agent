"""Cross-file duplicate detection.

1. Duplicate blocks: identical runs of >= N significant lines (whitespace-insensitive,
   comments/blank/brace-only/import lines ignored), found with rolling window hashes.
2. Repeated logic: functions whose bodies have the same *structure* once identifiers,
   numbers and strings are normalized - candidates for a shared helper.
"""
from __future__ import annotations

import hashlib
import io
import re
import tokenize
from collections import defaultdict

from ..models import FunctionInfo, Issue
from ..textutil import split_lines
from .cfamily import strip_code

_TRIVIAL = re.compile(r"^[\s{}()\[\];,]*$|^(else|try|finally|do|end|break|continue|pass|return|\}\s*else\s*\{)\s*[:;{]?$")
_IMPORT = re.compile(r"^(import\s|from\s+\S+\s+import\s|use\s|package\s|#include|require\(|const\s+\w+\s*=\s*require\()")
_COMMENT = re.compile(r"^(#|//|/\*|\*|\*/|<\?php|\?>)")

KEYWORDS = set("""
if else elif for while return def class try except finally with as import from in is not and or
lambda yield await async break continue pass raise global nonlocal del assert True False None
function const let var new this typeof instanceof switch case default throw catch do void
public private protected static final abstract interface extends implements package throws
null true false echo foreach array fn match readonly self super
""".split())


def _significant_lines(text: str, lang: str) -> list[tuple[int, str]]:
    stripped_src = text if lang == "python" else strip_code(text, lang)
    out = []
    raw_lines = split_lines(text)
    for i, line in enumerate(split_lines(stripped_src), start=1):
        norm = " ".join(line.split())
        raw = " ".join(raw_lines[i - 1].split()) if i - 1 < len(raw_lines) else norm
        if not norm or len(norm) < 4 or _TRIVIAL.match(norm) or _IMPORT.match(norm) or _COMMENT.match(norm):
            continue
        if lang == "python" and norm.startswith(("@", '"""', "'''")):
            continue
        # compare on the real text (strings included) so only true copies match
        out.append((i, raw))
    return out


def find_duplicate_blocks(sources: dict[str, tuple[str, str]], min_lines: int) -> list[Issue]:
    """sources: path -> (language, text)."""
    seqs: dict[str, list[tuple[int, str]]] = {p: _significant_lines(t, lang) for p, (lang, t) in sources.items()}
    occ: dict[str, list[tuple[str, int]]] = defaultdict(list)
    for path, seq in seqs.items():
        for i in range(len(seq) - min_lines + 1):
            window = "\n".join(s for _, s in seq[i:i + min_lines])
            occ[hashlib.md5(window.encode()).hexdigest()].append((path, i))

    covered: set[tuple[str, int]] = set()
    groups: dict[tuple, list[tuple[str, int, int]]] = {}
    for path, seq in seqs.items():
        for i in range(len(seq) - min_lines + 1):
            if (path, i) in covered:
                continue
            window = "\n".join(s for _, s in seq[i:i + min_lines])
            locs = occ[hashlib.md5(window.encode()).hexdigest()]
            if len(locs) < 2:
                continue
            # extend the run as long as every location keeps matching
            others = [(p, j) for p, j in locs if (p, j) != (path, i) and (p, j) not in covered]
            others = [(p, j) for p, j in others if not (p == path and abs(j - i) < min_lines)]
            if not others:
                continue
            length = min_lines
            while True:
                k = i + length
                if k >= len(seq):
                    break
                nxt = seq[k][1]
                if all(j + length < len(seqs[p]) and seqs[p][j + length][1] == nxt for p, j in others):
                    length += 1
                else:
                    break
            members = [(path, i)] + others
            for p, j in members:
                for d in range(length - min_lines + 1):
                    covered.add((p, j + d))
            spans = []
            for p, j in members:
                s = seqs[p]
                spans.append((p, s[j][0], s[j + length - 1][0]))
            groups[(path, i)] = spans

    issues = []
    for spans in groups.values():
        spans.sort()
        first = spans[0]
        n_lines = first[2] - first[1] + 1
        where = "; ".join(f"{p}:{a}-{b}" for p, a, b in spans[1:4]) + (" ..." if len(spans) > 4 else "")
        issues.append(Issue(
            file=first[0], line=first[1], end_line=first[2], category="duplicate_code",
            severity="medium" if n_lines < 15 else "high",
            title=f"Duplicate code block ({n_lines} lines, {len(spans)} copies)",
            message=(f"The same block of code appears {len(spans)} times (also at {where}). "
                     "When a bug is fixed in one copy, the others are easily forgotten."),
            suggestion="Move the shared code into one function and call it from each place.",
            metrics={"lines": n_lines, "copies": len(spans)},
            related=[{"file": p, "line": a, "end_line": b} for p, a, b in spans[1:]],
        ))
    return issues


def _structure_tokens(body: str, lang: str) -> list[str]:
    toks = []
    if lang == "python":
        try:
            for tok in tokenize.generate_tokens(io.StringIO(body).readline):
                if tok.type == tokenize.NAME:
                    toks.append(tok.string if tok.string in KEYWORDS else "ID")
                elif tok.type == tokenize.NUMBER:
                    toks.append("N")
                elif tok.type == tokenize.STRING or tok.type in (getattr(tokenize, "FSTRING_START", -1),):
                    toks.append("S")
                elif tok.type == tokenize.OP:
                    toks.append(tok.string)
        except (tokenize.TokenError, IndentationError, SyntaxError):
            return []
        return toks
    stripped = strip_code(body, lang)
    for m in re.finditer(r"[A-Za-z_$][\w$]*|\d[\w.]*|['\"`]\s*['\"`]|[^\s\w]", stripped):
        t = m.group(0)
        if t[0].isalpha() or t[0] in "_$":
            toks.append(t if t in KEYWORDS else "ID")
        elif t[0].isdigit():
            toks.append("N")
        elif t[0] in "'\"`":
            toks.append("S")
        else:
            toks.append(t)
    return toks


def find_repeated_logic(functions: list[FunctionInfo], texts: dict[str, list[str]], min_lines: int = 5) -> list[Issue]:
    buckets: dict[str, list[FunctionInfo]] = defaultdict(list)
    exact: dict[str, str] = {}
    for f in functions:
        if f.length < min_lines or f.file not in texts:
            continue
        lines = texts[f.file]
        # body without the signature line, so differently named functions still match
        body = "".join(lines[f.start_line:f.end_line])
        toks = _structure_tokens(_dedent(body), f.language)
        if len(toks) < 25:
            continue
        key = hashlib.md5((f.language + " ".join(toks)).encode()).hexdigest()
        buckets[key].append(f)
        exact[f.id] = " ".join(body.split())
    issues = []
    for group in buckets.values():
        if len(group) < 2:
            continue
        bodies = {exact[f.id] for f in group}
        if len(bodies) == 1:
            continue  # textually identical bodies are already reported as duplicate blocks
        group.sort(key=lambda f: (f.file, f.start_line))
        first = group[0]
        names = ", ".join(f"'{f.qualname}' ({f.file}:{f.start_line})" for f in group[:5])
        issues.append(Issue(
            file=first.file, line=first.start_line, end_line=first.end_line, category="repeated_logic",
            severity="medium",
            title=f"Same logic repeated in {len(group)} functions",
            message=(f"These functions follow exactly the same steps and differ only in names or literal values: {names}."),
            suggestion="Write one parameterized function and have the others call it (or replace them).",
            symbol=first.qualname, function_id=first.id,
            metrics={"copies": len(group)},
            related=[{"file": f.file, "line": f.start_line, "end_line": f.end_line, "symbol": f.qualname} for f in group[1:]],
        ))
    return issues


def _dedent(body: str) -> str:
    lines = body.split("\n")
    indents = [len(l) - len(l.lstrip()) for l in lines if l.strip()]
    cut = min(indents) if indents else 0
    return "\n".join(l[cut:] if len(l) >= cut else l for l in lines)
