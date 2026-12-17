"""Quick clean: paste a few lines, get the cleaned code back with the changes, in one request.

Pipeline: static analysis -> AI cleanup of the whole snippet (if a key is configured) ->
static validation -> side-by-side diff. If the AI is unavailable or its result fails
validation, the deterministic rule-based fixes (unused imports) are used instead.
Nothing in the snippet is executed.
"""
from __future__ import annotations

import shutil
import tempfile
from pathlib import Path

from .analysis import analyze_project
from .config import Settings
from .ingest import language_for, sanitize_relpath
from .models import RISK_ORDER, Issue
from .patching import apply_replacements, ranges_overlap, side_by_side
from .refactor.ai_refactor import AIError
from .refactor.rule_fixes import build_rule_fix
from .refactor.validate import validate_change
from .textutil import to_lf

MAX_SNIPPET_LINES = 800
MAX_SNIPPET_BYTES = 200_000
AI_RISK = {"none": "safe", "low": "low", "medium": "medium", "high": "high"}


class QuickCleanError(Exception):
    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


def _max_risk(*risks: str) -> str:
    return max(risks, key=lambda r: RISK_ORDER[r])


def _safe_validate(path: str, lang: str, original: str, new: str) -> dict:
    try:
        return validate_change(path, lang, original, new)
    except (SyntaxError, ValueError, RecursionError):
        # the original itself doesn't parse, so it can't be compared
        return {"syntax_ok": True, "checks": [], "risk": "medium",
                "warnings": ["The original code has syntax errors, so the cleaned version could not be fully compared to it."]}


def _rule_cleanup(code: str, lang: str, issues: list[Issue]) -> tuple[str, list[str], set[str]]:
    replacements, changes, fixed = [], [], set()
    for issue in sorted(issues, key=lambda i: i.line):
        if not issue.fixable:
            continue
        fix = build_rule_fix(code, lang, issue)
        if fix is None or any(ranges_overlap((issue.line, issue.end_line), (a, b)) for a, b, _ in replacements):
            continue
        replacements.append((issue.line, issue.end_line, fix[1]))
        changes.append(f"Removed unused import {issue.symbol.replace(',', ', ')} (it is never used).")
        fixed.add(issue.id)
    return (apply_replacements(code, replacements) if replacements else code), changes, fixed


def quick_clean(code: str, filename: str, cfg: Settings, refactorer=None) -> dict:
    code = to_lf(code)
    if not code.strip():
        raise QuickCleanError("Paste some code first.")
    if len(code.encode("utf-8")) > MAX_SNIPPET_BYTES or code.count("\n") > MAX_SNIPPET_LINES:
        raise QuickCleanError(f"That is more than {MAX_SNIPPET_LINES} lines. Upload it as a file or ZIP instead, "
                              "which handles large code function by function.", 413)
    if not code.endswith("\n"):
        code += "\n"
    name = sanitize_relpath(filename or "") or ""
    name = Path(name).name if name else ""
    lang = language_for(name) if name else None
    if lang is None:
        raise QuickCleanError("Choose a language (Python, JavaScript, TypeScript, Java or PHP).")

    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix="quick-", dir=cfg.data_dir))
    try:
        (tmp / name).write_text(code, encoding="utf-8", newline="")
        pa = analyze_project(tmp, [name], cfg)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    issues = pa.issues
    parse_ok = bool(pa.files) and pa.files[0]["status"] == "analyzed"

    cleaned, changes, fixed_ids = _rule_cleanup(code, lang, issues)
    summary = "Removed unused imports." if changes else ""
    explanations: dict[str, str] = {}
    risk_notes: list[str] = []
    ai_risk = "safe"
    mode = "rules"
    ai_error = None

    if refactorer is not None and parse_ok:
        try:
            proposal = refactorer.clean_snippet(name, lang, code, issues)
            candidate = to_lf(proposal.refactored_code)
            if candidate and not candidate.endswith("\n"):
                candidate += "\n"
            if proposal.no_change or not candidate.strip() or candidate == code:
                mode, cleaned, changes, summary = "ai", code, [], proposal.summary
            else:
                v = _safe_validate(name, lang, code, candidate)
                if v["syntax_ok"]:
                    mode, cleaned, changes, summary = "ai", candidate, proposal.changes, proposal.summary
                    ai_risk = AI_RISK.get(proposal.behavior_change_risk, "medium")
                    risk_notes = proposal.risk_notes
                    explanations = {e.issue_id: e.how_fixed for e in proposal.issue_explanations}
                else:
                    ai_error = "The AI's version did not pass the syntax check, so only the safe rule-based fixes are shown."
        except AIError as exc:
            ai_error = f"{exc} Showing only the safe rule-based fixes."
    elif refactorer is not None and not parse_ok:
        ai_error = "The code has syntax errors, so it was not sent for AI cleanup. Fix the syntax and try again."

    changed = cleaned != code
    validation = _safe_validate(name, lang, code, cleaned) if changed else {"checks": [], "warnings": [], "risk": "safe"}
    risk = _max_risk(validation["risk"], ai_risk) if changed else "safe"
    if changed and mode == "rules" and fixed_ids and lang in ("python", "javascript", "typescript"):
        risk = _max_risk(risk, "low")
        risk_notes = ["If a module was imported only for its side effects, removing the import changes behavior."]

    return {
        "filename": name,
        "language": lang,
        "original": code,
        "cleaned": cleaned,
        "changed": changed,
        "rows": side_by_side(code, cleaned, 1),
        "summary": summary,
        "changes": changes,
        "risk": risk,
        "risk_notes": risk_notes,
        "warnings": validation.get("warnings", []),
        "checks": validation.get("checks", []),
        "parse_ok": parse_ok,
        "issues": [
            {"line": i.line, "end_line": i.end_line, "severity": i.severity, "category": i.category,
             "title": i.title, "message": i.message, "suggestion": i.suggestion,
             "fixed": i.id in fixed_ids if mode == "rules" else None,
             "how_fixed": explanations.get(i.id)}
            for i in sorted(issues, key=lambda i: (i.line, i.title))
        ],
        "mode": mode,
        "ai_error": ai_error,
        "tested": False,
    }
