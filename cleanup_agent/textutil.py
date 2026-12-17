"""Small text helpers that keep line numbering identical to the parsers."""
from __future__ import annotations

import re

_LINE_RE = re.compile(r"[^\n]*\n|[^\n]+$")


def split_lines(text: str) -> list[str]:
    """Split on '\\n' only (str.splitlines also splits on \\x0c, \\u2028, ...,
    which would disagree with the line numbers reported by parsers)."""
    return _LINE_RE.findall(text)


def line_slice(lines: list[str], start: int, end: int) -> str:
    """1-based inclusive line range as text."""
    return "".join(lines[start - 1:end])


def to_lf(text: str) -> str:
    return text.replace("\r\n", "\n")


def indent_of(line: str) -> str:
    return line[: len(line) - len(line.lstrip(" \t"))]


def line_of_offset(text: str, offset: int) -> int:
    return text.count("\n", 0, offset) + 1


class LineIndex:
    """Fast offset -> line lookups."""

    def __init__(self, text: str) -> None:
        self.starts = [0]
        for m in re.finditer("\n", text):
            self.starts.append(m.end())

    def line(self, offset: int) -> int:
        lo, hi = 0, len(self.starts) - 1
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if self.starts[mid] <= offset:
                lo = mid
            else:
                hi = mid - 1
        return lo + 1


SNAKE_RE = re.compile(r"^_{0,2}[a-z][a-z0-9_]*$")
CAMEL_RE = re.compile(r"^[_$]?[a-z][a-zA-Z0-9$]*$")
PASCAL_RE = re.compile(r"^_?[A-Z][a-zA-Z0-9]*$")
UPPER_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")
VAGUE_FUNCTION_NAMES = {
    "foo", "bar", "baz", "temp", "tmp", "func", "function", "do_stuff", "dostuff",
    "doit", "do_it", "doIt", "doStuff", "stuff", "thing", "func1", "func2",
    "method1", "method2", "test1", "helper1", "process1", "handle1", "fn", "f1", "f2",
}
VAGUE_VAR_RE = re.compile(r"^(temp|tmp|data|val|value|obj|foo|bar|baz|var|res|result|thing|stuff|x|a|b)\d+$")
AMBIGUOUS_NAMES = {"l", "O", "I"}
