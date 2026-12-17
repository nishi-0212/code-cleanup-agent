"""Python analysis on the real AST (plus pyflakes for unused names)."""
from __future__ import annotations

import ast

from pyflakes import checker as pf_checker
from pyflakes import messages as pf_messages

from ..config import Settings
from ..models import FileAnalysis, FunctionInfo, Issue
from ..textutil import (
    AMBIGUOUS_NAMES, PASCAL_RE, SNAKE_RE, VAGUE_FUNCTION_NAMES, VAGUE_VAR_RE, split_lines,
)

FUNC_NODES = (ast.FunctionDef, ast.AsyncFunctionDef)
NESTING_NODES = (ast.If, ast.For, ast.AsyncFor, ast.While, ast.With, ast.AsyncWith, ast.Try, ast.Match)
if hasattr(ast, "TryStar"):
    NESTING_NODES = NESTING_NODES + (ast.TryStar,)

# Calls that commonly fail at runtime (I/O, parsing, network, processes).
RISKY_CALLS = {
    "open": "opening a file",
    "json.load": "parsing JSON", "json.loads": "parsing JSON",
    "requests.get": "a network request", "requests.post": "a network request",
    "requests.put": "a network request", "requests.delete": "a network request",
    "requests.patch": "a network request", "requests.request": "a network request",
    "urlopen": "a network request", "urllib.request.urlopen": "a network request",
    "subprocess.run": "running a process", "subprocess.check_output": "running a process",
    "subprocess.check_call": "running a process", "subprocess.Popen": "running a process",
    "pickle.load": "unpickling data", "pickle.loads": "unpickling data",
    "yaml.load": "parsing YAML", "yaml.safe_load": "parsing YAML",
    "sqlite3.connect": "opening a database", "os.remove": "deleting a file",
    "os.rename": "renaming a file", "shutil.copy": "copying files", "shutil.move": "moving files",
    "shutil.rmtree": "deleting a folder", "socket.create_connection": "a network connection",
}
UNITTEST_CAMEL = {
    "setUp", "tearDown", "setUpClass", "tearDownClass", "setUpModule", "tearDownModule",
    "asyncSetUp", "asyncTearDown", "addCleanup", "maxDiff",
}


def _dotted(node: ast.AST) -> str | None:
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
        return ".".join(reversed(parts))
    return None


def _iter_no_nested(node: ast.AST):
    """Walk a function body without descending into nested defs/classes."""
    stack = list(ast.iter_child_nodes(node))
    while stack:
        n = stack.pop()
        yield n
        if isinstance(n, FUNC_NODES + (ast.ClassDef,)):
            continue
        stack.extend(ast.iter_child_nodes(n))


def cyclomatic_complexity(func: ast.AST) -> int:
    c = 1
    for n in _iter_no_nested(func):
        if isinstance(n, (ast.If, ast.For, ast.AsyncFor, ast.While, ast.IfExp, ast.ExceptHandler)):
            c += 1
        elif isinstance(n, ast.BoolOp):
            c += len(n.values) - 1
        elif isinstance(n, ast.comprehension):
            c += 1 + len(n.ifs)
        elif isinstance(n, ast.match_case):
            c += 1
    return c


def nesting_depth(func: ast.AST) -> int:
    best = 0

    def visit(stmts: list, depth: int) -> None:
        nonlocal best
        for s in stmts:
            if isinstance(s, FUNC_NODES + (ast.ClassDef,)):
                continue
            if isinstance(s, NESTING_NODES):
                d = depth + 1
                best = max(best, d)
                if isinstance(s, ast.If):
                    visit(s.body, d)
                    orelse = s.orelse
                    # `elif` chains are not deeper nesting
                    while len(orelse) == 1 and isinstance(orelse[0], ast.If):
                        visit(orelse[0].body, d)
                        orelse = orelse[0].orelse
                    visit(orelse, d)
                elif isinstance(s, ast.Match):
                    for case in s.cases:
                        visit(case.body, d)
                else:
                    for field in ("body", "orelse", "finalbody"):
                        visit(getattr(s, field, []) or [], d)
                    for h in getattr(s, "handlers", []) or []:
                        visit(h.body, d)

    visit(func.body, 0)
    return best


def _import_full_names(node: ast.Import | ast.ImportFrom) -> list[tuple[ast.alias, str]]:
    """Names as pyflakes reports them, e.g. 'numpy as np', 'a.b.c', '.x'."""
    out = []
    for alias in node.names:
        if isinstance(node, ast.Import):
            full = alias.name
        else:
            prefix = "." * (node.level or 0) + (node.module or "")
            if node.module:
                full = f"{prefix}.{alias.name}"
            else:
                full = f"{prefix}{alias.name}"
        if alias.asname:
            full += f" as {alias.asname}"
        out.append((alias, full))
    return out


def analyze_python(path: str, text: str, cfg: Settings) -> FileAnalysis:
    result = FileAnalysis()
    lines = split_lines(text)
    try:
        tree = ast.parse(text, filename=path, type_comments=False)
    except SyntaxError as exc:
        result.parse_ok = False
        ln = exc.lineno or 1
        result.issues.append(Issue(
            file=path, line=ln, end_line=ln, category="parse_error", severity="medium",
            title="Syntax error - file could not be analyzed",
            message=f"Python could not parse this file ({exc.msg}). It was skipped for deeper analysis.",
            suggestion="Fix the syntax error first; no automated changes are proposed for this file.",
        ))
        return result

    parents: dict[ast.AST, ast.AST] = {}
    for node in ast.walk(tree):
        for child in ast.iter_child_nodes(node):
            parents[child] = node

    is_init = path.endswith("__init__.py")
    is_test = "/tests/" in f"/{path}" or path.rsplit("/", 1)[-1].startswith("test_")

    # ---- unused imports / variables via pyflakes ----------------------------
    try:
        pf = pf_checker.Checker(tree, filename=path, withDoctest=False)
        messages = pf.messages
    except Exception:  # pyflakes should not crash analysis
        messages = []
    unused_imports: dict[str, list[int]] = {}
    for m in messages:
        if isinstance(m, pf_messages.UnusedImport):
            unused_imports.setdefault(m.message_args[0], []).append(m.lineno)
        elif isinstance(m, pf_messages.UnusedVariable):
            name = m.message_args[0]
            result.issues.append(Issue(
                file=path, line=m.lineno, end_line=m.lineno, category="unused_variable", severity="low",
                title=f"Unused variable '{name}'",
                message=f"'{name}' is assigned a value that is never read afterwards.",
                suggestion=(
                    f"Remove the assignment, or keep only the right-hand side if it has side effects. "
                    f"If it is intentional, name it '_'."
                ),
                symbol=name,
            ))
        elif isinstance(m, pf_messages.ImportStarUsed):
            result.issues.append(Issue(
                file=path, line=m.lineno, end_line=m.lineno, category="maintainability", severity="medium",
                title=f"Wildcard import from '{m.message_args[0]}'",
                message="'import *' hides where names come from and can silently overwrite other names.",
                suggestion="Import only the names you use, e.g. 'from module import a, b'.",
            ))

    for node in ast.walk(tree):
        if not isinstance(node, (ast.Import, ast.ImportFrom)):
            continue
        if isinstance(node, ast.ImportFrom) and node.module == "__future__":
            continue
        unused_here = []
        for alias, full in _import_full_names(node):
            linenos = unused_imports.get(full, [])
            if any(node.lineno <= ln <= (node.end_lineno or node.lineno) for ln in linenos):
                unused_here.append(alias.asname or alias.name)
        if not unused_here:
            continue
        in_try = isinstance(parents.get(node), ast.Try)
        names = ", ".join(f"'{n}'" for n in unused_here)
        note = ""
        if is_init:
            note = " This is an __init__.py, so the import may be a deliberate re-export - check before removing."
        elif in_try:
            note = " It is inside a try block (an optional-dependency check?), so it is not auto-removed."
        result.issues.append(Issue(
            file=path, line=node.lineno, end_line=node.end_lineno or node.lineno,
            category="unused_import", severity="low",
            title=f"Unused import {names}",
            message=f"{names} {'is' if len(unused_here) == 1 else 'are'} imported but never used in this file.{note}",
            suggestion="Remove the unused import to reduce clutter and load time.",
            symbol=",".join(unused_here),
            fixable=not (is_init or in_try),
        ))

    # ---- functions ----------------------------------------------------------
    def qualname_of(fn: ast.AST) -> str:
        parts = [fn.name]
        p = parents.get(fn)
        while p is not None:
            if isinstance(p, (ast.ClassDef,) + FUNC_NODES):
                parts.append(p.name)
            p = parents.get(p)
        return ".".join(reversed(parts))

    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef):
            if not PASCAL_RE.match(node.name):
                result.issues.append(Issue(
                    file=path, line=node.lineno, end_line=node.lineno, category="naming", severity="low",
                    title=f"Class '{node.name}' is not PascalCase",
                    message="Python classes are conventionally named in PascalCase (e.g. 'OrderService').",
                    suggestion="Rename the class (and its usages) to PascalCase. Renaming affects callers, so do it deliberately.",
                    symbol=node.name,
                ))
            continue
        if not isinstance(node, FUNC_NODES):
            continue
        start = min([node.lineno] + [d.lineno for d in node.decorator_list])
        end = node.end_lineno or node.lineno
        args = node.args
        params = [a.arg for a in args.posonlyargs + args.args + args.kwonlyargs]
        if params and params[0] in ("self", "cls") and isinstance(parents.get(node), ast.ClassDef):
            params = params[1:]
        n_params = len(params) + (1 if args.vararg else 0) + (1 if args.kwarg else 0)
        qual = qualname_of(node)
        info = FunctionInfo(
            file=path, language="python", name=node.name, qualname=qual,
            start_line=start, end_line=end, params=n_params,
            complexity=cyclomatic_complexity(node), nesting=nesting_depth(node),
        )
        result.functions.append(info)
        result.issues.extend(_function_issues(path, node, info, lines, cfg, is_test))
    return result


def _function_issues(path: str, node, info: FunctionInfo, lines: list[str], cfg: Settings, is_test: bool) -> list[Issue]:
    issues: list[Issue] = []
    common = dict(file=path, symbol=info.qualname, function_id=info.id)
    body_len = info.length

    if info.complexity > cfg.complexity_warn:
        sev = "high" if info.complexity > cfg.complexity_high else "medium"
        issues.append(Issue(
            line=info.start_line, end_line=info.end_line, category="complexity", severity=sev,
            title=f"'{info.qualname}' is too complex (complexity {info.complexity})",
            message=(
                f"This function has {info.complexity} independent paths through it (cyclomatic complexity). "
                f"Above {cfg.complexity_warn}, code becomes hard to read, test and change safely."
            ),
            suggestion="Split decision logic into small, well-named helper functions, use early returns, or replace long if/elif chains with a lookup table.",
            metrics={"complexity": info.complexity}, **common,
        ))
    if body_len > cfg.long_function_lines:
        issues.append(Issue(
            line=info.start_line, end_line=info.end_line, category="long_function",
            severity="medium" if body_len < cfg.long_function_lines * 2 else "high",
            title=f"'{info.qualname}' is long ({body_len} lines)",
            message=f"Functions longer than {cfg.long_function_lines} lines usually do several jobs at once, which makes them hard to understand.",
            suggestion="Extract each distinct step into its own function with a descriptive name.",
            metrics={"lines": body_len}, **common,
        ))
    if info.nesting >= cfg.nesting_warn:
        issues.append(Issue(
            line=info.start_line, end_line=info.end_line, category="deep_nesting", severity="medium",
            title=f"'{info.qualname}' is deeply nested ({info.nesting} levels)",
            message="Blocks nested inside blocks force the reader to keep many conditions in mind at once.",
            suggestion="Use guard clauses (return/continue early), invert conditions, or move inner blocks into helper functions.",
            metrics={"nesting": info.nesting}, **common,
        ))
    if info.params > cfg.max_params:
        issues.append(Issue(
            line=node.lineno, end_line=node.lineno, category="maintainability", severity="low",
            title=f"'{info.qualname}' takes {info.params} parameters",
            message="Long parameter lists are easy to call incorrectly.",
            suggestion="Group related parameters into a dataclass/dict, or split the function.",
            metrics={"params": info.params}, **common,
        ))

    # naming
    name = node.name
    if not (name.startswith("__") and name.endswith("__")) and name not in UNITTEST_CAMEL and not name.startswith("visit"):
        problem = None
        if not SNAKE_RE.match(name):
            problem = "is not snake_case, the Python convention for functions"
        elif name in VAGUE_FUNCTION_NAMES or len(name.strip("_")) <= 1:
            problem = "does not describe what the function does"
        if problem:
            issues.append(Issue(
                line=node.lineno, end_line=node.lineno, category="naming", severity="low",
                title=f"Function name '{name}' {problem.split(',')[0]}",
                message=f"The name '{name}' {problem}.",
                suggestion="Rename it to a descriptive snake_case verb phrase (e.g. 'calculate_total'). Renaming changes the public API, so update every caller.",
                **common,
            ))
    bad_locals = set()
    for n in _iter_no_nested(node):
        if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store):
            if n.id in AMBIGUOUS_NAMES or VAGUE_VAR_RE.match(n.id):
                bad_locals.add(n.id)
    for a in node.args.args + node.args.kwonlyargs + node.args.posonlyargs:
        if a.arg in AMBIGUOUS_NAMES or VAGUE_VAR_RE.match(a.arg):
            bad_locals.add(a.arg)
    if bad_locals:
        names = ", ".join(sorted(bad_locals))
        issues.append(Issue(
            line=node.lineno, end_line=info.end_line, category="naming", severity="low",
            title=f"Unclear variable names in '{info.qualname}': {names}",
            message=f"Names like {names} don't say what the value means, and 'l', 'O', 'I' are easily confused with 1 and 0.",
            suggestion="Rename local variables to describe their content (e.g. 'retry_count', 'customer').",
            **common,
        ))

    # error handling
    risky: dict[str, int] = {}
    has_try = any(isinstance(n, ast.Try) for n in _iter_no_nested(node))
    for n in _iter_no_nested(node):
        if isinstance(n, ast.ExceptHandler):
            if n.type is None:
                issues.append(Issue(
                    line=n.lineno, end_line=n.lineno, category="error_handling", severity="medium",
                    title="Bare 'except:' clause",
                    message="A bare 'except:' also catches KeyboardInterrupt and SystemExit and hides real bugs.",
                    suggestion="Catch the specific exceptions you expect (e.g. 'except ValueError:').",
                    **common,
                ))
            body = n.body
            if len(body) == 1 and isinstance(body[0], (ast.Pass,)) or (
                len(body) == 1 and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant)
                and body[0].value.value is Ellipsis
            ):
                issues.append(Issue(
                    line=n.lineno, end_line=n.end_lineno or n.lineno, category="error_handling", severity="medium",
                    title="Exception silently swallowed",
                    message="The error is caught and ignored, so failures disappear without a trace.",
                    suggestion="Log the exception, handle it meaningfully, or let it propagate.",
                    **common,
                ))
        if isinstance(n, ast.Call):
            name_c = _dotted(n.func)
            if name_c in RISKY_CALLS and name_c not in risky:
                risky[name_c] = n.lineno
    if risky and not has_try and not is_test:
        what = ", ".join(sorted({RISKY_CALLS[k] for k in risky}))
        calls = ", ".join(f"{k}()" for k in sorted(risky))
        issues.append(Issue(
            line=min(risky.values()), end_line=max(risky.values()), category="error_handling", severity="low",
            title=f"No error handling around {calls} in '{info.qualname}'",
            message=(
                f"This function does {what}, which can fail at runtime (missing file, bad input, network error), "
                f"but nothing here handles that failure. If callers already handle it, this is fine."
            ),
            suggestion="Wrap the risky call in try/except for the specific exceptions and give the caller a clear error, or document that the function raises.",
            **common,
        ))
    for default in node.args.defaults + [d for d in node.args.kw_defaults if d is not None]:
        if isinstance(default, (ast.List, ast.Dict, ast.Set)) or (
            isinstance(default, ast.Call) and _dotted(default.func) in ("list", "dict", "set")
        ):
            issues.append(Issue(
                line=default.lineno, end_line=default.lineno, category="maintainability", severity="medium",
                title=f"Mutable default argument in '{info.qualname}'",
                message="A list/dict/set default is created once and shared between calls, so changes leak from one call to the next.",
                suggestion="Use 'None' as the default and create the list/dict inside the function.",
                **common,
            ))
            break
    for n in _iter_no_nested(node):
        if isinstance(n, ast.Compare):
            for op, comp in zip(n.ops, n.comparators):
                if isinstance(op, (ast.Eq, ast.NotEq)) and isinstance(comp, ast.Constant) and comp.value is None:
                    issues.append(Issue(
                        line=n.lineno, end_line=n.lineno, category="maintainability", severity="low",
                        title="Comparison to None with '=='",
                        message="'== None' can be overridden by custom classes; 'is None' is the reliable check.",
                        suggestion="Use 'is None' / 'is not None'.",
                        **common,
                    ))
                    break
        if isinstance(n, ast.Global):
            issues.append(Issue(
                line=n.lineno, end_line=n.lineno, category="maintainability", severity="low",
                title=f"Uses global variable(s): {', '.join(n.names)}",
                message="Functions that modify globals are hard to test and reason about.",
                suggestion="Pass the value in as a parameter and return the new value, or wrap the state in a class.",
                **common,
            ))
    return issues
