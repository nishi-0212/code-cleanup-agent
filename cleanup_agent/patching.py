"""Suggestions are line-range replacements on the ORIGINAL file.

Applying never touches the uploaded project: it returns new text that is
written only into the downloadable output.
"""
from __future__ import annotations

import difflib

from .textutil import split_lines, to_lf


def _normalize_block(text: str, newline: str, keep_trailing_newline: bool) -> list[str]:
    if text == "":
        return []
    text = to_lf(text)
    if keep_trailing_newline and not text.endswith("\n"):
        text += "\n"
    lines = split_lines(text)
    return [l[:-1] + newline if l.endswith("\n") else l for l in lines]


def ranges_overlap(a: tuple[int, int], b: tuple[int, int]) -> bool:
    return a[0] <= b[1] and b[0] <= a[1]


def apply_replacements(text: str, replacements: list[tuple[int, int, str]]) -> str:
    """replacements: (start_line, end_line, new_text) on 1-based inclusive line numbers
    of `text`. They must not overlap (callers check). Applied bottom-up."""
    newline = "\r\n" if "\r\n" in text else "\n"
    lines = split_lines(text)
    for start, end, new in sorted(replacements, key=lambda r: r[0], reverse=True):
        last_had_nl = end <= len(lines) and lines[end - 1].endswith("\n")
        lines[start - 1:end] = _normalize_block(new, newline, last_had_nl)
    return "".join(lines)


def unified_diff(path: str, old: str, new: str, context: int = 3) -> str:
    diff = difflib.unified_diff(
        split_lines(to_lf(old)), split_lines(to_lf(new)),
        fromfile=f"a/{path}", tofile=f"b/{path}", n=context,
    )
    out = []
    for line in diff:
        out.append(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n")
    return "".join(out)


def side_by_side(original: str, proposed: str, start_line: int) -> list[dict]:
    """Rows for a two-column diff view of one suggestion."""
    a = to_lf(original).split("\n")
    b = to_lf(proposed).split("\n")
    if a and a[-1] == "":
        a.pop()
    if b and b[-1] == "":
        b.pop()
    rows = []
    sm = difflib.SequenceMatcher(a=a, b=b, autojunk=False)
    new_no = start_line
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            for k in range(i2 - i1):
                rows.append({"type": "same", "l_no": start_line + i1 + k, "l": a[i1 + k], "r_no": new_no + j1 + k, "r": b[j1 + k]})
        else:
            n = max(i2 - i1, j2 - j1)
            for k in range(n):
                li, rj = i1 + k, j1 + k
                rows.append({
                    "type": tag,
                    "l_no": start_line + li if li < i2 else None, "l": a[li] if li < i2 else None,
                    "r_no": new_no + rj if rj < j2 else None, "r": b[rj] if rj < j2 else None,
                })
    return rows
