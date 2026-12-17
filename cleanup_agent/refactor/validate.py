"""Static validation of a proposed change. Never executes project code.

For JavaScript, `node --check` is used: it only parses the file.
"""
from __future__ import annotations

import ast
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from pyflakes import checker as pf_checker
from pyflakes import messages as pf_messages

from ..analysis.cfamily import balanced, strip_code
from ..analysis.generic_analyzer import _find_functions

NODE = shutil.which("node")


def _py_defs(tree: ast.AST) -> dict[str, ast.AST]:
    """qualname -> def node for module-level and class-level definitions."""
    out: dict[str, ast.AST] = {}

    def visit(body, prefix):
        for n in body:
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                q = f"{prefix}{n.name}"
                out[q] = n
                if isinstance(n, ast.ClassDef):
                    visit(n.body, q + ".")
    visit(tree.body, "")
    return out


def _signature(fn: ast.AST) -> str:
    if isinstance(fn, ast.ClassDef):
        return "class"
    a = fn.args
    parts = [
        [x.arg for x in a.posonlyargs], [x.arg for x in a.args], [x.arg for x in a.kwonlyargs],
        a.vararg.arg if a.vararg else None, a.kwarg.arg if a.kwarg else None,
        len(a.defaults), [d is not None for d in a.kw_defaults],
        isinstance(fn, ast.AsyncFunctionDef),
    ]
    return repr(parts)


def _undefined_names(tree: ast.AST, path: str) -> set[str]:
    try:
        msgs = pf_checker.Checker(tree, filename=path).messages
    except Exception:
        return set()
    return {m.message_args[0] for m in msgs if isinstance(m, pf_messages.UndefinedName)}


def validate_python(path: str, original: str, new: str, target_qualname: str | None) -> dict:
    checks, warnings = [], []
    try:
        new_tree = ast.parse(new)
        compile(new, path, "exec")
        checks.append({"name": "Python syntax", "ok": True, "detail": "parses and compiles"})
    except SyntaxError as exc:
        checks.append({"name": "Python syntax", "ok": False, "detail": f"line {exc.lineno}: {exc.msg}"})
        return {"syntax_ok": False, "checks": checks, "warnings": warnings, "risk": "high"}
    old_tree = ast.parse(original)
    old_defs, new_defs = _py_defs(old_tree), _py_defs(new_tree)
    missing = [q for q in old_defs if q not in new_defs]
    if missing:
        warnings.append(f"Definitions removed or renamed: {', '.join(missing)} - callers may break.")
    checks.append({"name": "Public definitions preserved", "ok": not missing,
                   "detail": "all functions/classes still defined" if not missing else ", ".join(missing)})
    changed_sigs = [q for q in old_defs if q in new_defs and _signature(old_defs[q]) != _signature(new_defs[q])]
    if changed_sigs:
        warnings.append(f"Signature changed for: {', '.join(changed_sigs)} - existing calls may break.")
    checks.append({"name": "Signatures unchanged", "ok": not changed_sigs,
                   "detail": "same parameters" if not changed_sigs else ", ".join(changed_sigs)})
    if target_qualname and target_qualname in old_defs and target_qualname not in new_defs:
        warnings.append(f"The refactored function '{target_qualname}' no longer exists under that name.")
    new_undef = _undefined_names(new_tree, path) - _undefined_names(old_tree, path)
    if new_undef:
        warnings.append(f"Uses names that are not defined anywhere: {', '.join(sorted(new_undef))}.")
    checks.append({"name": "No new undefined names", "ok": not new_undef,
                   "detail": "pyflakes found none" if not new_undef else ", ".join(sorted(new_undef))})
    risk = "high" if (missing or changed_sigs or new_undef) else "safe"
    return {"syntax_ok": True, "checks": checks, "warnings": warnings, "risk": risk}


def _node_check(text: str) -> tuple[bool | None, str]:
    if not NODE:
        return None, "node not installed"
    is_module = re.search(r"^\s*(import|export)\b", text, re.M) is not None
    with tempfile.TemporaryDirectory(prefix="cleanup-check-") as tmp:
        f = Path(tmp) / ("check.mjs" if is_module else "check.cjs")
        f.write_text(text, encoding="utf-8")
        try:
            # --check parses only; it never runs the code
            proc = subprocess.run([NODE, "--check", str(f)], capture_output=True, text=True, timeout=20,
                                  cwd=tmp, env={"PATH": "", "SYSTEMROOT": os.environ.get("SYSTEMROOT", "")})
        except (subprocess.TimeoutExpired, OSError) as exc:
            return None, f"node --check failed to run: {exc}"
    if proc.returncode == 0:
        return True, "node --check passed"
    err = (proc.stderr or proc.stdout).strip().splitlines()
    detail = next((l for l in err if "SyntaxError" in l), err[-1] if err else "syntax error")
    return False, detail


def validate_cfamily(path: str, lang: str, original: str, new: str, target_name: str | None) -> dict:
    checks, warnings = [], []
    syntax_ok = True
    ok, detail = balanced(strip_code(new, lang))
    checks.append({"name": "Brackets balanced", "ok": ok, "detail": detail or "(), {}, [] all match"})
    syntax_ok = syntax_ok and ok
    js_checked = False
    if lang == "javascript" and not path.endswith(".jsx"):
        node_ok, node_detail = _node_check(new)
        if node_ok is False:
            # Only blame the change if the original file passed the same check
            # (e.g. JSX inside a .js file fails node --check either way).
            orig_ok, _ = _node_check(original)
            if orig_ok is not True:
                node_ok = None
        if node_ok is not None:
            js_checked = True
            checks.append({"name": "JavaScript syntax (node --check)", "ok": node_ok, "detail": node_detail})
            syntax_ok = syntax_ok and node_ok
    if lang == "javascript" and not js_checked:
        warnings.append("Full JavaScript syntax check was not possible for this file; only a structural check ran.")
    if lang in ("typescript", "java", "php"):
        warnings.append(f"Only a structural check was possible for {lang}; compile the project to confirm.")
    old_names = {f[0] for f in _find_functions(strip_code(original, lang), lang)}
    new_names = {f[0] for f in _find_functions(strip_code(new, lang), lang)}
    missing = sorted(old_names - new_names)
    if missing:
        warnings.append(f"Functions no longer found: {', '.join(missing)} - callers may break.")
    checks.append({"name": "Function names preserved", "ok": not missing,
                   "detail": "all functions still present" if not missing else ", ".join(missing)})
    if not syntax_ok or missing:
        risk = "high"
    elif lang in ("typescript", "java", "php") or not js_checked:
        risk = "low"
    else:
        risk = "safe"
    return {"syntax_ok": syntax_ok, "checks": checks, "warnings": warnings, "risk": risk}


def validate_change(path: str, lang: str, original: str, new: str, target: str | None = None) -> dict:
    if lang == "python":
        return validate_python(path, original, new, target)
    return validate_cfamily(path, lang, original, new, target.split(".")[-1] if target else None)
