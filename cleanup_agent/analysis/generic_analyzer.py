"""Heuristic analysis for JavaScript, TypeScript, Java and PHP.

Works on comment/string-stripped text so keywords inside strings or comments
are never counted. It is deliberately conservative: when unsure whether an
import is used, it assumes it is.
"""
from __future__ import annotations

import re

from ..config import Settings
from ..models import FileAnalysis, FunctionInfo, Issue
from ..textutil import (
    AMBIGUOUS_NAMES, CAMEL_RE, PASCAL_RE, SNAKE_RE, UPPER_RE, VAGUE_FUNCTION_NAMES,
    VAGUE_VAR_RE, LineIndex,
)
from .cfamily import match_bracket, split_top_level, strip_code

CONTROL_KEYWORDS = {
    "if", "for", "while", "switch", "catch", "function", "return", "with", "else",
    "do", "try", "finally", "foreach", "elseif", "new", "typeof", "await", "yield",
    "synchronized", "using", "throw", "case",
}
JS_IDENT = r"[A-Za-z_$][\w$]*"

JS_PATTERNS = [
    # function foo(  /  async function* foo<T>(
    re.compile(rf"\bfunction\s*\*?\s*(?P<name>{JS_IDENT})\s*(?:<[^>(]*>)?\s*\("),
    # const foo = function (  /  const foo = async (a, b) => {  /  const foo = x => {
    re.compile(rf"\b(?:const|let|var)\s+(?P<name>{JS_IDENT})\s*(?::[^=;]+)?=\s*(?:async\s+)?(?:function\b[^(]*\(|(?=\([^;]*?=>\s*\{{)\(|(?={JS_IDENT}\s*=>\s*\{{))"),
    # object / class property arrow or function: foo: function(  | foo = async () => {
    re.compile(rf"^\s*(?:(?:public|private|protected|static|readonly)\s+)*(?P<name>{JS_IDENT})\s*(?::\s*[^=;\n]+)?[:=]\s*(?:async\s+)?(?:function\b[^(]*\(|(?=\([^;]*?=>\s*\{{)\()", re.M),
    # class / object methods: foo(a, b) {   async foo() {   get foo() {
    re.compile(rf"^\s*(?:(?:public|private|protected|static|async|readonly|override|abstract|get|set|export|default)\s+)*\*?\s*(?P<name>{JS_IDENT})\s*(?:<[^>(]*>)?\s*\((?=[^;{{}}]*\)\s*(?::\s*[^{{;]+)?\{{)", re.M),
]
JAVA_PATTERNS = [
    re.compile(
        r"^[ \t]*(?:@\w+(?:\([^)]*\))?\s+)*(?:(?:public|protected|private|static|final|abstract|synchronized|native|default|strictfp)\s+)*"
        r"(?:<[^>]+>\s+)?(?:[\w$.]+(?:<[^;{}()]*>)?(?:\[\])*\s+)?(?P<name>[A-Za-z_$][\w$]*)\s*\((?=[^;{}]*\)\s*(?:throws\s+[\w.,\s]+)?\{)",
        re.M,
    ),
]
PHP_PATTERNS = [
    re.compile(r"\bfunction\s+&?\s*(?P<name>[A-Za-z_]\w*)\s*\("),
]

RISKY = {
    "javascript": [(r"\bJSON\.parse\s*\(", "JSON.parse()"), (r"\bfetch\s*\(", "fetch()"),
                   (r"\bfs\.\w+Sync\s*\(", "synchronous file access"), (r"\breadFile\s*\(", "readFile()")],
    "php": [(r"\bjson_decode\s*\(", "json_decode()"), (r"\bfile_get_contents\s*\(", "file_get_contents()"),
            (r"\bfopen\s*\(", "fopen()"), (r"\bcurl_exec\s*\(", "curl_exec()"), (r"\bunserialize\s*\(", "unserialize()")],
}
RISKY["typescript"] = RISKY["javascript"]

CONTROL_HEADER = re.compile(r"(?:^|[\s;}])(if|else|for|foreach|while|do|switch|try|catch|finally)\b[^{]*$")


def _params_count(param_text: str, lang: str) -> int:
    parts = split_top_level(param_text)
    if lang == "typescript" and parts and parts[0].startswith("this"):
        parts = parts[1:]
    return len(parts)


def _complexity(body: str) -> int:
    c = 1
    c += len(re.findall(r"\b(?:if|elseif|for|foreach|while|case|catch)\b", body))
    c += body.count("&&") + body.count("||")
    c += len(re.findall(r"\?(?![.?:\]\)])(?=[^;\n]*:)", body))  # ternaries (not ?. ?? ?:)
    return c


def _nesting(body: str) -> int:
    """Max depth of control-flow blocks (if/for/while/try...) inside a body."""
    stack: list[bool] = []
    best = 0
    seg_start = 0
    for k, ch in enumerate(body):
        if ch == "{":
            header = body[seg_start:k]
            is_ctrl = bool(CONTROL_HEADER.search(header))
            stack.append(is_ctrl)
            best = max(best, sum(stack))
            seg_start = k + 1
        elif ch == "}":
            if stack:
                stack.pop()
            seg_start = k + 1
        elif ch == ";":
            seg_start = k + 1
    return best


def _find_functions(stripped: str, lang: str) -> list[tuple[str, int, int, int, str]]:
    """Return (name, def_start_offset, body_open, body_close, param_text)."""
    patterns = {"javascript": JS_PATTERNS, "typescript": JS_PATTERNS, "java": JAVA_PATTERNS, "php": PHP_PATTERNS}[lang]
    found: dict[int, tuple] = {}
    for pat in patterns:
        for m in pat.finditer(stripped):
            name = m.group("name")
            if name in CONTROL_KEYWORDS:
                continue
            # locate the parameter list '(' at/after the name
            paren = stripped.find("(", m.start("name"))
            if paren == -1 or paren > m.end() + 1:
                # arrow function with single bare param: name = x => {
                arrow = stripped.find("=>", m.start("name"))
                if arrow == -1:
                    continue
                param_text = stripped[m.end():arrow].strip()
                brace = stripped.find("{", arrow)
                if brace == -1 or stripped[arrow + 2:brace].strip():
                    continue
            else:
                close = match_bracket(stripped, paren)
                if close == -1:
                    continue
                param_text = stripped[paren + 1:close]
                brace = -1
                k = close + 1
                limit = min(len(stripped), close + 400)
                while k < limit:
                    ch = stripped[k]
                    if ch == "{":
                        brace = k
                        break
                    if ch in ";}" or (ch == "=" and stripped[k:k + 2] != "=>"):
                        break
                    k += 1
                if brace == -1:
                    continue
                between = stripped[close + 1:brace]
                if lang in ("javascript", "typescript") and "=>" not in between and between.strip() and not between.strip().startswith(":"):
                    continue
            end = match_bracket(stripped, brace)
            if end == -1 or brace in found:
                continue
            line_start = stripped.rfind("\n", 0, m.start("name")) + 1
            found[brace] = (name, line_start, brace, end, param_text)
    return sorted(found.values(), key=lambda t: t[1])


def analyze_cfamily(path: str, text: str, lang: str, cfg: Settings) -> FileAnalysis:
    result = FileAnalysis()
    stripped = strip_code(text, lang)
    idx = LineIndex(text)
    is_test = bool(re.search(r"(^|/)(tests?|__tests__|spec)/|\.(test|spec)\.[jt]sx?$|Test\.java$|Test\.php$", path))

    for name, def_off, body_open, body_close, param_text in _find_functions(stripped, lang):
        start_line = idx.line(def_off)
        end_line = idx.line(body_close)
        body = stripped[body_open + 1:body_close]
        info = FunctionInfo(
            file=path, language=lang, name=name, qualname=name, start_line=start_line, end_line=end_line,
            params=_params_count(param_text, lang), complexity=_complexity(body), nesting=_nesting(body),
        )
        result.functions.append(info)
        result.issues.extend(_function_issues(path, lang, info, body, text[body_open + 1:body_close],
                                              idx.line(body_open), cfg, is_test))

    _qualify_nested(result.functions)
    result.issues.extend(_unused_imports(path, text, stripped, lang, idx))
    result.issues.extend(_file_issues(path, text, stripped, lang, idx))
    return result


def _qualify_nested(functions: list[FunctionInfo]) -> None:
    """Give nested functions a dotted qualname (outer.inner) for display."""
    for f in functions:
        parents = [g for g in functions if g is not f and g.start_line <= f.start_line and g.end_line >= f.end_line
                   and (g.start_line, -g.end_line) < (f.start_line, -f.end_line)]
        if parents:
            parent = max(parents, key=lambda g: g.start_line)
            f.qualname = f"{parent.name}.{f.name}"


def _function_issues(path, lang, info: FunctionInfo, body: str, raw_body: str, body_line: int,
                     cfg: Settings, is_test: bool) -> list[Issue]:
    issues: list[Issue] = []
    common = dict(file=path, symbol=info.qualname, function_id=info.id)
    if info.complexity > cfg.complexity_warn:
        issues.append(Issue(
            line=info.start_line, end_line=info.end_line, category="complexity",
            severity="high" if info.complexity > cfg.complexity_high else "medium",
            title=f"'{info.name}' is too complex (complexity ~{info.complexity})",
            message=(f"This function has about {info.complexity} independent paths through it. "
                     f"Above {cfg.complexity_warn}, code becomes hard to read, test and change safely."),
            suggestion="Split decision logic into small helper functions, use early returns, or replace long if/else chains with a lookup object/map.",
            metrics={"complexity": info.complexity}, **common,
        ))
    if info.length > cfg.long_function_lines:
        issues.append(Issue(
            line=info.start_line, end_line=info.end_line, category="long_function",
            severity="medium" if info.length < cfg.long_function_lines * 2 else "high",
            title=f"'{info.name}' is long ({info.length} lines)",
            message=f"Functions longer than {cfg.long_function_lines} lines usually do several jobs at once.",
            suggestion="Extract each distinct step into its own well-named function.",
            metrics={"lines": info.length}, **common,
        ))
    if info.nesting >= cfg.nesting_warn:
        issues.append(Issue(
            line=info.start_line, end_line=info.end_line, category="deep_nesting", severity="medium",
            title=f"'{info.name}' is deeply nested ({info.nesting} levels)",
            message="Blocks nested inside blocks force the reader to track many conditions at once.",
            suggestion="Use guard clauses (return/continue early) or move inner blocks into helper functions.",
            metrics={"nesting": info.nesting}, **common,
        ))
    if info.params > cfg.max_params:
        issues.append(Issue(
            line=info.start_line, end_line=info.start_line, category="maintainability", severity="low",
            title=f"'{info.name}' takes {info.params} parameters",
            message="Long parameter lists are easy to call with arguments in the wrong order.",
            suggestion="Pass an options object / parameter class instead, or split the function.",
            metrics={"params": info.params}, **common,
        ))

    # naming
    name = info.name
    ok_style = {
        "java": CAMEL_RE.match(name) or name[:1].isupper(),  # constructors are PascalCase
        "php": CAMEL_RE.match(name) or SNAKE_RE.match(name) or name.startswith("__"),
    }.get(lang, CAMEL_RE.match(name) or PASCAL_RE.match(name))  # JS/TS: components are PascalCase
    if not ok_style or name in VAGUE_FUNCTION_NAMES or len(name.strip("_$")) <= 1:
        why = "does not follow the usual naming style" if not ok_style else "does not describe what the function does"
        issues.append(Issue(
            line=info.start_line, end_line=info.start_line, category="naming", severity="low",
            title=f"Function name '{name}' {why}",
            message=f"The name '{name}' {why} ({'camelCase' if lang != 'php' else 'camelCase or snake_case'} verb phrases are expected).",
            suggestion="Rename it to a descriptive verb phrase (e.g. 'calculateTotal'). Renaming changes the API, so update every caller.",
            **common,
        ))
    var_re = {
        "php": r"\$(?P<n>[A-Za-z_]\w*)\s*=(?!=)",
        "java": r"(?:^|[;{(]\s*)(?:final\s+)?[A-Za-z_][\w<>\[\],.?]*\s+(?P<n>[a-z_]\w*)\s*=(?!=)",
    }.get(lang, rf"\b(?:const|let|var)\s+(?P<n>{JS_IDENT})\s*(?::[^=;]+)?=(?!=)")
    declared = {}
    for m in re.finditer(var_re, body, re.M):
        declared.setdefault(m.group("n"), m.start("n"))
    bad = sorted(n for n in declared if n in AMBIGUOUS_NAMES or VAGUE_VAR_RE.match(n))
    if bad:
        issues.append(Issue(
            line=info.start_line, end_line=info.end_line, category="naming", severity="low",
            title=f"Unclear variable names in '{name}': {', '.join(bad)}",
            message=f"Names like {', '.join(bad)} don't say what the value means.",
            suggestion="Rename local variables to describe their content (e.g. 'retryCount', 'customer').",
            **common,
        ))
    # unused locals (declared once, never referenced again in the function)
    superglobals = {"this", "_GET", "_POST", "_SERVER", "_SESSION", "_COOKIE", "_FILES", "_ENV", "GLOBALS", "_REQUEST"}
    for var, off in declared.items():
        if var in superglobals or var == "_":
            continue
        ref = rf"\${re.escape(var)}\b" if lang == "php" else rf"(?<![\w$.]){re.escape(var)}\b"
        if len(re.findall(ref, raw_body)) == 1 and "compact(" not in raw_body and "eval(" not in raw_body:
            line = body_line + body.count("\n", 0, off)
            issues.append(Issue(
                line=line, end_line=line, category="unused_variable", severity="low",
                title=f"Unused variable '{var}'",
                message=f"'{var}' is assigned a value that is never read afterwards.",
                suggestion="Remove the variable (keep the right-hand side only if it has a side effect).",
                symbol=var, function_id=info.id, file=path,
            ))

    # error handling
    if lang in RISKY and not is_test:
        hits = [label for pat, label in RISKY[lang] if re.search(pat, body)]
        if hits and not re.search(r"\btry\b", body) and ".catch(" not in body.replace(" ", ""):
            if not (lang == "php" and re.search(r"===\s*false|json_last_error|!==\s*false", body)):
                issues.append(Issue(
                    line=info.start_line, end_line=info.end_line, category="error_handling", severity="low",
                    title=f"No error handling around {', '.join(hits)} in '{name}'",
                    message=("These calls can fail at runtime (bad input, missing file, network error) and nothing "
                             "here handles the failure. If callers already handle it, this is fine."),
                    suggestion="Wrap the risky call in try/catch (or check its return value) and give the caller a clear error.",
                    **common,
                ))
    return issues


def _unused_imports(path: str, text: str, stripped: str, lang: str, idx: LineIndex) -> list[Issue]:
    """Usage is counted in the ORIGINAL text (comments/docblocks included) so that
    names referenced only in JSDoc/PHPDoc/annotations are treated as used."""
    issues = []
    imports = []  # (names, start_off, end_off, label)
    if lang in ("javascript", "typescript"):
        for m in re.finditer(r"^[ \t]*import\s+(?!\()(?P<spec>[^;'\"`]*?)\s+from\s*['\"][^'\"]*['\"]\s*;?", stripped, re.M):
            spec = m.group("spec")
            names = _js_import_names(spec)
            imports.append((names, m.start(), m.end(), "import"))
    elif lang == "java":
        for m in re.finditer(r"^[ \t]*import\s+(?:static\s+)?(?P<q>[\w.]+)\s*;", stripped, re.M):
            q = m.group("q")
            imports.append(([q.rsplit(".", 1)[-1]], m.start(), m.end(), "import"))
    elif lang == "php":
        for m in re.finditer(r"^use\s+(?!function\b|const\b)(?P<q>[\w\\]+)(?:\s+as\s+(?P<alias>\w+))?\s*;", stripped, re.M):
            name = m.group("alias") or m.group("q").rsplit("\\", 1)[-1]
            imports.append(([name], m.start(), m.end(), "use"))
    if not imports:
        return issues
    # text with all import statements removed, for counting usages
    masked = list(text)
    for _, a, b, _ in imports:
        for k in range(a, b):
            if masked[k] != "\n":
                masked[k] = " "
    rest = "".join(masked)
    has_jsx = lang in ("javascript", "typescript") and re.search(r"<[A-Za-z][\w.]*[\s/>]", stripped) is not None
    for names, a, b, label in imports:
        unused = []
        for name in names:
            if name == "React" and has_jsx:
                continue  # classic JSX transform needs React in scope
            if not re.search(rf"(?<![\w$]){re.escape(name)}(?![\w$])", rest):
                unused.append(name)
        if not unused:
            continue
        ln, end_ln = idx.line(a + (len(text[a:b]) - len(text[a:b].lstrip()))), idx.line(b - 1)
        listed = ", ".join(f"'{n}'" for n in unused)
        issues.append(Issue(
            file=path, line=ln, end_line=end_ln, category="unused_import", severity="low",
            title=f"Unused {label} {listed}",
            message=f"{listed} {'is' if len(unused) == 1 else 'are'} imported but never used in this file.",
            suggestion="Remove the unused import to reduce clutter" + (
                " and bundle size." if lang in ("javascript", "typescript") else "."),
            symbol=",".join(unused), fixable=True,
        ))
    return issues


def _js_import_names(spec: str) -> list[str]:
    spec = re.sub(r"^type\s+", "", spec.strip())
    names = []
    brace = re.search(r"\{([^}]*)\}", spec)
    if brace:
        for part in brace.group(1).split(","):
            part = re.sub(r"^\s*type\s+", "", part.strip())
            if not part:
                continue
            alias = re.split(r"\s+as\s+", part)
            names.append(alias[-1].strip())
        spec = spec[:brace.start()] + spec[brace.end():]
    ns = re.search(rf"\*\s*as\s+({JS_IDENT})", spec)
    if ns:
        names.append(ns.group(1))
        spec = spec[:ns.start()] + spec[ns.end():]
    default = spec.strip().strip(",").strip()
    if default and re.fullmatch(JS_IDENT, default):
        names.insert(0, default)
    return names


def _file_issues(path: str, text: str, stripped: str, lang: str, idx: LineIndex) -> list[Issue]:
    issues = []

    def first_line(m: re.Match) -> int:
        return idx.line(m.start())

    # empty catch blocks (an explanatory comment inside counts as intentional)
    for m in re.finditer(r"\bcatch\s*(?:\([^)]*\))?\s*\{(\s*)\}", stripped):
        if text[m.start(1):m.end(1)].strip():
            continue
        ln = first_line(m)
        issues.append(Issue(
            file=path, line=ln, end_line=idx.line(m.end()), category="error_handling", severity="medium",
            title="Empty catch block",
            message="The error is caught and ignored, so failures disappear without a trace.",
            suggestion="Log the error, handle it, or rethrow it. If ignoring is intended, add a comment saying why.",
        ))
    if lang == "java":
        for m in re.finditer(r"\bcatch\s*\([^)]*\)\s*\{\s*\w+\.printStackTrace\(\)\s*;\s*\}", stripped):
            issues.append(Issue(
                file=path, line=first_line(m), end_line=idx.line(m.end()), category="error_handling", severity="low",
                title="Exception only printed, not handled",
                message="printStackTrace() writes to stderr and then carries on as if nothing failed.",
                suggestion="Use a logger and either recover properly or rethrow a meaningful exception.",
            ))
    if lang in ("javascript", "typescript"):
        loose = list(re.finditer(r"(?<![=!<>])(==|!=)(?!=)", stripped))
        if loose:
            issues.append(Issue(
                file=path, line=first_line(loose[0]), end_line=first_line(loose[-1]), category="maintainability",
                severity="low", title=f"Loose equality used {len(loose)} time(s)",
                message="'==' and '!=' convert types before comparing ('0' == 0 is true), which causes subtle bugs.",
                suggestion="Use '===' and '!=='. Check each case: '== null' deliberately matches undefined too.",
                metrics={"count": len(loose)},
            ))
        var_uses = list(re.finditer(r"\bvar\s+[A-Za-z_$]", stripped))
        if var_uses:
            issues.append(Issue(
                file=path, line=first_line(var_uses[0]), end_line=first_line(var_uses[-1]), category="maintainability",
                severity="low", title=f"'var' declarations used {len(var_uses)} time(s)",
                message="'var' is function-scoped and hoisted, which makes accidental reuse easy.",
                suggestion="Use 'const' (or 'let' if the variable is reassigned).",
                metrics={"count": len(var_uses)},
            ))
    debug = {"javascript": r"\bconsole\.log\s*\(", "typescript": r"\bconsole\.log\s*\(",
             "java": r"\bSystem\.out\.print(?:ln)?\s*\(", "php": r"\b(?:var_dump|print_r)\s*\("}.get(lang)
    if debug:
        hits = list(re.finditer(debug, stripped))
        if hits and not re.search(r"(^|/)(cli|bin|scripts?)/", path):
            issues.append(Issue(
                file=path, line=first_line(hits[0]), end_line=first_line(hits[-1]), category="maintainability",
                severity="low", title=f"Debug output left in code ({len(hits)} call(s))",
                message="Debug printing in application code clutters logs and can leak data.",
                suggestion="Remove it or replace it with a proper logger.",
                metrics={"count": len(hits)},
            ))
    for m in re.finditer(r"\bclass\s+([A-Za-z_]\w*)", stripped):
        if not PASCAL_RE.match(m.group(1)) and not UPPER_RE.match(m.group(1)):
            issues.append(Issue(
                file=path, line=first_line(m), end_line=first_line(m), category="naming", severity="low",
                title=f"Class '{m.group(1)}' is not PascalCase",
                message="Classes are conventionally named in PascalCase (e.g. 'OrderService').",
                suggestion="Rename the class and its usages.", symbol=m.group(1),
            ))
    return issues
