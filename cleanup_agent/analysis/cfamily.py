"""Lexical helpers for brace-based languages (JavaScript, TypeScript, Java, PHP).

`strip_code` blanks out comments and string/regex literal *contents* while
keeping every character offset and newline, so offsets found in the stripped
text map 1:1 onto the original source.
"""
from __future__ import annotations

_REGEX_PRECEDERS = set("(,=:[!&|?{};+-*%<>~^")
_REGEX_KEYWORDS = ("return", "typeof", "case", "do", "else", "in", "of", "void", "yield", "await")


def _blank(ch: str) -> str:
    return ch if ch in "\r\n" else " "


def strip_code(src: str, lang: str) -> str:
    out = list(src)
    n = len(src)
    i = 0
    last_sig = ""  # last significant (non-space) char outside literals
    is_js = lang in ("javascript", "typescript")
    is_php = lang == "php"

    def blank_range(a: int, b: int) -> None:
        for k in range(a, min(b, n)):
            out[k] = _blank(src[k])

    while i < n:
        c = src[i]
        nxt = src[i + 1] if i + 1 < n else ""
        # line comments
        if (c == "/" and nxt == "/") or (is_php and c == "#" and nxt != "["):
            j = src.find("\n", i)
            j = n if j == -1 else j
            blank_range(i, j)
            i = j
            continue
        if c == "/" and nxt == "*":
            j = src.find("*/", i + 2)
            j = n if j == -1 else j + 2
            blank_range(i, j)
            i = j
            continue
        if c in ("'", '"') or (c == "`" and is_js):
            quote = c
            j = i + 1
            while j < n:
                ch = src[j]
                if ch == "\\":
                    out[j] = " "
                    if j + 1 < n:
                        out[j + 1] = _blank(src[j + 1])
                    j += 2
                    continue
                if ch == quote:
                    break
                if quote == "`" and ch == "$" and j + 1 < n and src[j + 1] == "{":
                    # keep template expressions visible: ${ ... }
                    depth = 0
                    while j < n:
                        if src[j] == "{":
                            depth += 1
                        elif src[j] == "}":
                            depth -= 1
                            if depth == 0:
                                break
                        j += 1
                    j += 1
                    continue
                if quote != "`" and ch == "\n" and not is_php:
                    break  # unterminated single-line string
                out[j] = _blank(ch)
                j += 1
            i = j + 1
            last_sig = quote
            continue
        if is_js and c == "/" and nxt not in ("/", "*") and _regex_allowed(src, i, last_sig):
                # regex literal
                j = i + 1
                in_class = False
                while j < n and src[j] != "\n":
                    ch = src[j]
                    if ch == "\\":
                        out[j] = " "
                        if j + 1 < n:
                            out[j + 1] = " "
                        j += 2
                        continue
                    if ch == "[":
                        in_class = True
                    elif ch == "]":
                        in_class = False
                    elif ch == "/" and not in_class:
                        break
                    out[j] = " "
                    j += 1
                i = j + 1
                last_sig = "/"
                continue
        if not c.isspace():
            last_sig = c
        i += 1
    return "".join(out)


def _regex_allowed(src: str, i: int, last_sig: str) -> bool:
    """A '/' starts a regex literal when it cannot be a division operator."""
    if last_sig == "" or last_sig in _REGEX_PRECEDERS:
        return True
    k = i - 1
    while k >= 0 and src[k].isspace():
        k -= 1
    end = k + 1
    while k >= 0 and (src[k].isalnum() or src[k] in "_$"):
        k -= 1
    return src[k + 1:end] in _REGEX_KEYWORDS


def match_bracket(text: str, open_idx: int) -> int:
    """Index of the bracket closing the one at open_idx (in stripped text), or -1."""
    pairs = {"(": ")", "{": "}", "[": "]"}
    opener = text[open_idx]
    closer = pairs[opener]
    depth = 0
    for k in range(open_idx, len(text)):
        ch = text[k]
        if ch == opener:
            depth += 1
        elif ch == closer:
            depth -= 1
            if depth == 0:
                return k
    return -1


def balanced(stripped: str) -> tuple[bool, str]:
    stack = []
    pairs = {")": "(", "}": "{", "]": "["}
    for k, ch in enumerate(stripped):
        if ch in "({[":
            stack.append((ch, k))
        elif ch in ")}]":
            if not stack or stack[-1][0] != pairs[ch]:
                return False, f"unexpected '{ch}' at offset {k}"
            stack.pop()
    if stack:
        return False, f"unclosed '{stack[-1][0]}'"
    return True, ""


def split_top_level(params: str) -> list[str]:
    parts, depth, cur = [], 0, []
    for ch in params:
        if ch in "([{<":
            depth += 1
        elif ch in ")]}>":
            depth -= 1
        if ch == "," and depth == 0:
            parts.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    if "".join(cur).strip():
        parts.append("".join(cur))
    return [p for p in (x.strip() for x in parts) if p]
