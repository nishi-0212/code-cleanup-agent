"""A session = one uploaded project and everything derived from it.

Layout on disk (data/sessions/<id>/):
  upload.zip      the archive exactly as uploaded (if a ZIP was uploaded)
  original/       safely extracted files - treated as read-only, never modified
  runs/           throwaway copies used for test runs
  state.json      analysis results, suggestions and their review status
"""
from __future__ import annotations

import json
import shutil
import threading
import time
import uuid
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

from .analysis import analyze_project
from .config import Settings
from .ingest import IngestResult, encode_source, language_for, read_source
from .models import CATEGORIES, RISK_ORDER, FunctionInfo, Issue, stable_id
from .patching import apply_replacements, ranges_overlap, side_by_side, unified_diff
from .refactor.ai_refactor import AIError, Refactorer, make_refactorer, pick_targets
from .refactor.rule_fixes import build_rule_fix
from .refactor.validate import validate_change
from .testing import compare, detect_tests, prepare_workdir, run_suite
from .textutil import line_slice, split_lines, to_lf

AI_RISK_MAP = {"none": "safe", "low": "low", "medium": "medium", "high": "high"}


class ReviewError(Exception):
    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Session:
    def __init__(self, sid: str, base: Path) -> None:
        self.id = sid
        self.dir = base / sid
        self.root = self.dir / "original"
        self.lock = threading.RLock()
        self.name = "project"
        self.created = _now()
        self.source = "zip"
        self.files: list[dict] = []
        self.functions: list[dict] = []
        self.issues: list[dict] = []
        self.suggestions: dict[str, dict] = {}
        self.skipped: list[dict] = []
        self.excluded_dirs: dict[str, int] = {}
        self.entry_map: dict[str, str] = {}
        self.strip_prefix = ""
        self.test_suites: list[dict] = []
        self.ai_job: dict = {"status": "idle"}
        self.test_job: dict = {"status": "idle"}
        self.notes: list[str] = []

    # ---------------------------------------------------------------- persistence
    FIELDS = ("id", "name", "created", "source", "files", "functions", "issues", "suggestions", "skipped",
              "excluded_dirs", "entry_map", "strip_prefix", "test_suites", "ai_job", "test_job", "notes")

    def save(self) -> None:
        with self.lock:
            data = {k: getattr(self, k) for k in self.FIELDS}
            tmp = self.dir / "state.json.tmp"
            tmp.write_text(json.dumps(data), encoding="utf-8")
            tmp.replace(self.dir / "state.json")

    @classmethod
    def load(cls, sid: str, base: Path) -> "Session | None":
        path = base / sid / "state.json"
        if not path.exists():
            return None
        s = cls(sid, base)
        data = json.loads(path.read_text(encoding="utf-8"))
        for k in cls.FIELDS:
            if k in data:
                setattr(s, k, data[k])
        for job in (s.ai_job, s.test_job):
            if job.get("status") == "running":  # server restarted mid-job
                job["status"] = "error"
                job["message"] = "Interrupted by a server restart."
        return s

    # ---------------------------------------------------------------- helpers
    @property
    def upload_zip(self) -> Path:
        return self.dir / "upload.zip"

    def source_text(self, rel: str):
        src, _ = read_source(self.root / rel, 50 * 1024 * 1024)
        return src

    def issue_objs(self) -> list[Issue]:
        return [Issue(**i) for i in self.issues]

    def function_objs(self) -> list[FunctionInfo]:
        out = []
        for f in self.functions:
            d = {k: v for k, v in f.items() if k != "length"}
            out.append(FunctionInfo(**d))
        return out


class SessionStore:
    def __init__(self, cfg: Settings) -> None:
        self.cfg = cfg
        self.base = cfg.data_dir / "sessions"
        self.base.mkdir(parents=True, exist_ok=True)
        self._sessions: dict[str, Session] = {}
        self._lock = threading.Lock()

    def new(self) -> Session:
        sid = uuid.uuid4().hex
        s = Session(sid, self.base)
        s.dir.mkdir(parents=True)
        with self._lock:
            self._sessions[sid] = s
        return s

    def get(self, sid: str) -> Session | None:
        if not sid.isalnum() or len(sid) != 32:
            return None
        with self._lock:
            s = self._sessions.get(sid)
            if s is None:
                s = Session.load(sid, self.base)
                if s:
                    self._sessions[sid] = s
            return s

    def discard(self, s: Session) -> None:
        with self._lock:
            self._sessions.pop(s.id, None)
        shutil.rmtree(s.dir, ignore_errors=True)

    def cleanup_expired(self) -> None:
        cutoff = time.time() - self.cfg.session_ttl_hours * 3600
        for d in self.base.iterdir():
            try:
                if d.is_dir() and d.stat().st_mtime < cutoff:
                    with self._lock:
                        self._sessions.pop(d.name, None)
                    shutil.rmtree(d, ignore_errors=True)
            except OSError:
                continue


# ====================================================================== analysis

def run_analysis(session: Session, ingest: IngestResult, cfg: Settings) -> None:
    pa = analyze_project(session.root, ingest.files, cfg)
    with session.lock:
        session.files = pa.files
        session.functions = [f.to_dict() for f in pa.functions]
        session.issues = [i.to_dict() for i in pa.issues]
        session.skipped = ingest.skipped
        session.excluded_dirs = ingest.excluded_dirs
        session.entry_map = ingest.entry_map
        session.strip_prefix = ingest.strip_prefix
        session.test_suites = detect_tests(session.root, ingest.files)
        session.suggestions = {}
        for issue in pa.issues:
            _add_rule_suggestion(session, issue)
        session.save()


def _add_rule_suggestion(session: Session, issue: Issue) -> None:
    lang = language_for(issue.file)
    src = session.source_text(issue.file)
    if src is None or lang is None:
        return
    fix = build_rule_fix(src.text, lang, issue)
    if fix is None:
        return
    original_block, new_block = fix
    new_text = apply_replacements(src.text, [(issue.line, issue.end_line, new_block)])
    validation = validate_change(issue.file, lang, src.text, new_text)
    notes = []
    if lang in ("python", "javascript", "typescript"):
        notes.append("If this module was imported only for its side effects (e.g. registering plugins), removing the import changes behavior.")
    risk = validation["risk"]
    if lang in ("python", "javascript", "typescript"):
        risk = max(risk, "low", key=lambda r: RISK_ORDER[r])
    names = issue.symbol.replace(",", ", ")
    sug = _make_suggestion(
        session, file=issue.file, lang=lang, start=issue.line, end=issue.end_line,
        original=original_block, proposed=new_block, source="rule",
        title=f"Remove unused import: {names}",
        summary=f"{names} {'is' if ',' not in issue.symbol else 'are'} never used in this file, so the import is removed. Nothing else changes.",
        explanations=[{"issue_id": issue.id, "explanation": issue.message, "how_fixed": "Removed from the import statement."}],
        changes=[f"Removed unused import {names}."], risk=risk, risk_notes=notes,
        validation=validation, issue_ids=[issue.id], symbol=None,
    )
    session.suggestions[sug["id"]] = sug


def _make_suggestion(session: Session, *, file, lang, start, end, original, proposed, source, title, summary,
                     explanations, changes, risk, risk_notes, validation, issue_ids, symbol, ai_risk=None) -> dict:
    sid = stable_id(session.id, file, start, end, source, proposed)
    status = "pending" if validation.get("syntax_ok", True) else "invalid"
    # `risk` already folds in the validation result (failed checks raise it to high)
    may_break = RISK_ORDER[risk] >= RISK_ORDER["medium"]
    return {
        "id": sid, "file": file, "language": lang, "start_line": start, "end_line": end,
        "original": to_lf(original), "proposed": to_lf(proposed), "source": source, "title": title,
        "summary": summary, "explanations": explanations, "changes": changes, "risk": risk,
        "ai_risk": ai_risk, "risk_notes": risk_notes, "validation": validation, "issue_ids": issue_ids,
        "symbol": symbol, "status": status, "may_break": may_break,
        "diff": unified_diff(file, original, proposed, context=2).split("\n", 2)[-1] if original != proposed else "",
        "rows": side_by_side(original, proposed, start), "created": _now(),
    }


# ====================================================================== AI job

def start_ai_job(session: Session, cfg: Settings, function_ids: list[str] | None, limit: int | None,
                 refactorer: Refactorer | None = None) -> dict:
    with session.lock:
        if session.ai_job.get("status") == "running":
            raise ReviewError("An AI refactoring job is already running for this project.", 409)
        already = {s["symbol"] + "@" + s["file"] for s in session.suggestions.values() if s["source"] == "ai" and s["symbol"]}
        targets = pick_targets(session.function_objs(), session.issue_objs(), limit or cfg.ai_max_functions, function_ids)
        targets = [(f, i) for f, i in targets if f"{f.qualname}@{f.file}" not in already]
        if not targets:
            raise ReviewError("No functions left that need AI refactoring (already processed or no structural issues).")
        session.ai_job = {"status": "running", "total": len(targets), "done": 0, "started": _now(),
                          "current": [], "results": [], "message": None}
        session.save()
    refactorer = refactorer or make_refactorer(cfg)
    thread = threading.Thread(target=_ai_worker, args=(session, cfg, targets, refactorer), daemon=True)
    thread.start()
    return session.ai_job


def _ai_worker(session: Session, cfg: Settings, targets, refactorer: Refactorer) -> None:
    def one(fn: FunctionInfo, issues: list[Issue]) -> dict:
        lang = fn.language
        src = session.source_text(fn.file)
        if src is None:
            return {"function": fn.qualname, "file": fn.file, "outcome": "error", "detail": "file unreadable"}
        lines = split_lines(src.text)
        original_block = line_slice(lines, fn.start_line, fn.end_line)
        try:
            proposal = refactorer.propose(fn.file, lang, src.text, fn, issues)
        except AIError as exc:
            return {"function": fn.qualname, "file": fn.file, "outcome": "error", "detail": str(exc)}
        new_block = proposal.refactored_code
        if not new_block.endswith("\n"):
            new_block += "\n"
        if proposal.no_change or to_lf(new_block).strip() == to_lf(original_block).strip():
            return {"function": fn.qualname, "file": fn.file, "outcome": "no_change",
                    "detail": proposal.summary or "No safe improvement found."}
        new_text = apply_replacements(src.text, [(fn.start_line, fn.end_line, new_block)])
        validation = validate_change(fn.file, lang, src.text, new_text, fn.qualname)
        ai_risk = AI_RISK_MAP.get(proposal.behavior_change_risk, "medium")
        risk = max(ai_risk, validation["risk"], key=lambda r: RISK_ORDER[r])
        risk_notes = list(proposal.risk_notes) + validation["warnings"]
        if not validation["syntax_ok"]:
            risk_notes.insert(0, "The proposed code failed the syntax check and cannot be accepted.")
        sug = _make_suggestion(
            session, file=fn.file, lang=lang, start=fn.start_line, end=fn.end_line,
            original=original_block, proposed=new_block, source="ai",
            title=f"Refactor '{fn.qualname}'", summary=proposal.summary,
            explanations=[e.model_dump() for e in proposal.issue_explanations],
            changes=list(proposal.changes), risk=risk, risk_notes=risk_notes, validation=validation,
            issue_ids=[i.id for i in issues], symbol=fn.qualname, ai_risk=proposal.behavior_change_risk,
        )
        with session.lock:
            session.suggestions[sug["id"]] = sug
        return {"function": fn.qualname, "file": fn.file, "outcome": "suggested" if validation["syntax_ok"] else "invalid",
                "detail": proposal.summary, "suggestion_id": sug["id"]}

    try:
        with ThreadPoolExecutor(max_workers=max(1, getattr(refactorer, "max_concurrency", cfg.ai_concurrency))) as pool:
            futures = {pool.submit(one, fn, issues): fn for fn, issues in targets}
            with session.lock:
                session.ai_job["current"] = [f.qualname for f, _ in targets]
            for fut in as_completed(futures):
                fn = futures[fut]
                try:
                    res = fut.result()
                except Exception as exc:  # never let one function kill the job
                    res = {"function": fn.qualname, "file": fn.file, "outcome": "error", "detail": f"internal error: {exc}"}
                with session.lock:
                    session.ai_job["done"] += 1
                    session.ai_job["results"].append(res)
                    session.ai_job["current"] = [c for c in session.ai_job["current"] if c != fn.qualname]
                    session.save()
        with session.lock:
            errors = sum(1 for r in session.ai_job["results"] if r["outcome"] == "error")
            session.ai_job.update(status="done", finished=_now(),
                                  message=f"{errors} function(s) failed." if errors else None)
            session.save()
    except Exception as exc:
        with session.lock:
            session.ai_job.update(status="error", finished=_now(), message=str(exc))
            session.save()


# ====================================================================== review

def set_status(session: Session, sug_id: str, status: str) -> dict:
    if status not in ("accepted", "rejected", "pending"):
        raise ReviewError("Status must be accepted, rejected or pending.")
    with session.lock:
        sug = session.suggestions.get(sug_id)
        if sug is None:
            raise ReviewError("Suggestion not found.", 404)
        if sug["status"] == "invalid":
            raise ReviewError("This suggestion failed validation and cannot be accepted.", 409)
        if status == "accepted":
            for other in session.suggestions.values():
                if (other["id"] != sug_id and other["status"] == "accepted" and other["file"] == sug["file"]
                        and ranges_overlap((other["start_line"], other["end_line"]), (sug["start_line"], sug["end_line"]))):
                    raise ReviewError(
                        f"This change overlaps an accepted change ('{other['title']}', lines "
                        f"{other['start_line']}-{other['end_line']}). Reject that one first.", 409)
        sug["status"] = status
        session.save()
        return sug


def bulk_status(session: Session, status: str, file: str | None, max_risk: str, source: str | None) -> dict:
    changed, skipped = 0, 0
    with session.lock:
        ordered = sorted(session.suggestions.values(), key=lambda s: (RISK_ORDER[s["risk"]], s["file"], s["start_line"]))
        for sug in ordered:
            if file and sug["file"] != file:
                continue
            if source and sug["source"] != source:
                continue
            if sug["status"] == "invalid" or sug["status"] == status:
                continue
            if status == "accepted" and RISK_ORDER[sug["risk"]] > RISK_ORDER[max_risk]:
                continue
            try:
                set_status(session, sug["id"], status)
                changed += 1
            except ReviewError:
                skipped += 1
    return {"changed": changed, "skipped_conflicts": skipped}


def modified_files(session: Session, statuses=("accepted",)) -> dict[str, str]:
    """path -> new text, for files with at least one suggestion in `statuses`."""
    per_file: dict[str, list[dict]] = {}
    for s in session.suggestions.values():
        if s["status"] in statuses:
            per_file.setdefault(s["file"], []).append(s)
    out = {}
    for path, sugs in per_file.items():
        src = session.source_text(path)
        if src is None:
            continue
        # drop overlaps (only possible for 'pending' previews): keep lower risk first
        chosen = []
        for s in sorted(sugs, key=lambda s: (RISK_ORDER[s["risk"]], s["start_line"])):
            if not any(ranges_overlap((c["start_line"], c["end_line"]), (s["start_line"], s["end_line"])) for c in chosen):
                chosen.append(s)
        out[path] = apply_replacements(src.text, [(s["start_line"], s["end_line"], s["proposed"]) for s in chosen])
    return out


def file_diff(session: Session, path: str, statuses=("accepted",)) -> str:
    src = session.source_text(path)
    if src is None:
        return ""
    new = modified_files(session, statuses).get(path)
    return unified_diff(path, src.text, new) if new is not None else ""


def combined_patch(session: Session) -> str:
    parts = []
    for path, new in sorted(modified_files(session).items()):
        src = session.source_text(path)
        parts.append(unified_diff(path, src.text, new))
    return "".join(parts)


def _encoded_modified(session: Session) -> dict[str, bytes]:
    out = {}
    for path, new in modified_files(session).items():
        src = session.source_text(path)
        out[path] = encode_source(new, src)
    return out


def build_output_zip(session: Session, dest: Path) -> Path:
    """Write the cleaned project. The original upload is only read, never changed."""
    modified = _encoded_modified(session)
    with zipfile.ZipFile(dest, "w", compression=zipfile.ZIP_DEFLATED) as out:
        if session.source == "zip" and session.upload_zip.exists():
            reverse = {v: k for k, v in session.entry_map.items()}
            with zipfile.ZipFile(session.upload_zip) as src:
                for info in src.infolist():
                    if info.is_dir():
                        continue
                    rel = reverse.get(info.filename)
                    if rel is None:
                        continue  # unsafe entries are never carried over
                    # keep the archive's own top-level folder, if it had one
                    zi = zipfile.ZipInfo(session.strip_prefix + rel, date_time=info.date_time)
                    zi.compress_type = zipfile.ZIP_DEFLATED
                    zi.external_attr = info.external_attr  # symlinks never reach entry_map
                    if rel in modified:
                        out.writestr(zi, modified[rel])
                    else:
                        with src.open(info) as fsrc, out.open(zi, "w") as fdst:
                            shutil.copyfileobj(fsrc, fdst, 64 * 1024)
        else:
            for f in sorted(session.root.rglob("*")):
                if f.is_file():
                    rel = f.relative_to(session.root).as_posix()
                    out.writestr(rel, modified.get(rel, f.read_bytes()))
    return dest


# ====================================================================== tests

def start_test_job(session: Session, cfg: Settings) -> dict:
    if not cfg.allow_test_execution:
        raise ReviewError("Test execution is disabled on this server (uploaded code is untrusted). "
                          "An administrator can enable it with CLEANUP_ALLOW_TEST_EXECUTION=1.", 403)
    runnable = [s for s in session.test_suites if s["runnable"]]
    if not runnable:
        raise ReviewError("No runnable test suite was found, so the changes cannot be verified automatically.")
    with session.lock:
        if session.test_job.get("status") == "running":
            raise ReviewError("Tests are already running.", 409)
        accepted = [s["id"] for s in session.suggestions.values() if s["status"] == "accepted"]
        session.test_job = {"status": "running", "started": _now(), "accepted_ids": accepted, "suites": []}
        session.save()
    threading.Thread(target=_test_worker, args=(session, cfg, runnable), daemon=True).start()
    return session.test_job


def _test_worker(session: Session, cfg: Settings, suites: list[dict]) -> None:
    try:
        runs = session.dir / "runs"
        before_dir, after_dir = runs / "before", runs / "after"
        prepare_workdir(session.root, before_dir, {})
        prepare_workdir(session.root, after_dir, _encoded_modified(session))
        results = []
        for suite in suites:
            before = run_suite(suite, before_dir, "before", cfg.test_timeout_seconds)
            after = run_suite(suite, after_dir, "after", cfg.test_timeout_seconds)
            results.append({"suite": suite["id"], "runner": suite["runner"], "before": before, "after": after,
                            "comparison": compare(before, after)})
        verdicts = [r["comparison"]["verdict"] for r in results]
        overall = ("regressions" if "regressions" in verdicts else
                   "inconclusive" if any(v in ("inconclusive", "no_results") for v in verdicts) else "no_regressions")
        with session.lock:
            session.test_job.update(status="done", finished=_now(), suites=results, verdict=overall)
            session.save()
    except Exception as exc:
        with session.lock:
            session.test_job.update(status="error", finished=_now(), message=str(exc))
            session.save()
    finally:
        shutil.rmtree(session.dir / "runs", ignore_errors=True)


# ====================================================================== views

def verification_status(session: Session, cfg: Settings) -> dict:
    suites = session.test_suites
    accepted = [s for s in session.suggestions.values() if s["status"] == "accepted"]
    job = session.test_job
    stale = job.get("status") == "done" and sorted(job.get("accepted_ids", [])) != sorted(s["id"] for s in accepted)
    if not suites:
        level, msg = "unverified", "No tests were found in this project. The proposed changes have NOT been verified by tests - review every change carefully."
    elif not any(s["runnable"] for s in suites):
        level, msg = "unverified", "Tests exist, but none can be run by this tool. The proposed changes have NOT been verified by tests."
    elif not cfg.allow_test_execution:
        level, msg = "unverified", "Tests were found but not run: test execution is disabled on this server because uploaded code is untrusted. The changes have NOT been verified by tests."
    elif job.get("status") != "done":
        level, msg = "pending", "Tests can be run to compare behavior before and after the accepted changes."
    elif stale:
        level, msg = "stale", "Accepted changes have changed since the last test run. Run the tests again."
    elif job.get("verdict") == "no_regressions":
        level, msg = "verified", "All tests that passed before the changes still pass after them. Only code covered by tests is verified."
    elif job.get("verdict") == "regressions":
        level, msg = "failed", "Some tests that passed before now fail. Reject the related changes before downloading."
    else:
        level, msg = "unverified", "The test run was inconclusive (timeout or no parsable results). The changes have NOT been fully verified."
    return {"level": level, "message": msg}


def dashboard(session: Session) -> dict:
    issues = session.issues
    cat_counts = {c: 0 for c in CATEGORIES}
    sev_counts = {"high": 0, "medium": 0, "low": 0}
    for i in issues:
        cat_counts[i["category"]] = cat_counts.get(i["category"], 0) + 1
        sev_counts[i["severity"]] = sev_counts.get(i["severity"], 0) + 1
    sugs = list(session.suggestions.values())
    by_status = {k: sum(1 for s in sugs if s["status"] == k) for k in ("pending", "accepted", "rejected", "invalid")}
    languages: dict[str, int] = {}
    for f in session.files:
        if f["status"] in ("analyzed", "parse_error"):
            languages[f["language"]] = languages.get(f["language"], 0) + 1
    complex_fns = {i["function_id"] for i in issues if i["category"] in ("complexity", "long_function", "deep_nesting") and i.get("function_id")}
    dup_issues = [i for i in issues if i["category"] == "duplicate_code"]
    top_files = sorted((f for f in session.files if f["issues"]), key=lambda f: -f["issues"])[:8]
    return {
        "files_total": len(session.files) + sum(session.excluded_dirs.values()) + len(session.skipped),
        "files_scanned": sum(1 for f in session.files if f["status"] in ("analyzed", "parse_error")),
        "files_skipped": sum(1 for f in session.files if f["status"] == "skipped") + len(session.skipped),
        "files_excluded": sum(session.excluded_dirs.values()),
        "functions": len(session.functions),
        "languages": languages,
        "total_issues": len(issues),
        "by_category": cat_counts,
        "by_severity": sev_counts,
        "duplicate_blocks": len(dup_issues),
        "duplicate_copies": sum(i["metrics"].get("copies", 2) for i in dup_issues),
        "repeated_logic": cat_counts.get("repeated_logic", 0),
        "complex_functions": len(complex_fns),
        "unused_imports": cat_counts.get("unused_import", 0),
        "unused_variables": cat_counts.get("unused_variable", 0),
        "suggestions_total": len(sugs),
        "suggestions_by_status": by_status,
        "suggestions_ai": sum(1 for s in sugs if s["source"] == "ai"),
        "suggestions_rule": sum(1 for s in sugs if s["source"] == "rule"),
        "suggestions_may_break": sum(1 for s in sugs if s["may_break"] and s["status"] != "invalid"),
        "files_with_proposals": len({s["file"] for s in sugs if s["status"] != "invalid"}),
        "files_modified": len({s["file"] for s in sugs if s["status"] == "accepted"}),
        "top_files": [{"path": f["path"], "issues": f["issues"]} for f in top_files],
    }


def report_markdown(session: Session, cfg: Settings) -> str:
    d = dashboard(session)
    v = verification_status(session, cfg)
    lines = [
        f"# Code Cleanup Report - {session.name}", "",
        f"Generated {_now()}", "",
        "## Summary", "",
        f"- Files scanned: {d['files_scanned']} (skipped {d['files_skipped']}, dependency/build folders excluded: {d['files_excluded']})",
        f"- Functions analyzed: {d['functions']}",
        f"- Issues detected: {d['total_issues']} (high {d['by_severity']['high']}, medium {d['by_severity']['medium']}, low {d['by_severity']['low']})",
        f"- Duplicate code blocks: {d['duplicate_blocks']} ({d['duplicate_copies']} copies); repeated-logic groups: {d['repeated_logic']}",
        f"- Complex / long / deeply nested functions: {d['complex_functions']}",
        f"- Unused imports: {d['unused_imports']}; unused variables: {d['unused_variables']}",
        f"- Suggested improvements: {d['suggestions_total']} (accepted {d['suggestions_by_status']['accepted']}, rejected {d['suggestions_by_status']['rejected']}, pending {d['suggestions_by_status']['pending']})",
        f"- Files modified in the cleaned project: {d['files_modified']}", "",
        "## Verification", "", f"**{v['level'].upper()}** - {v['message']}", "",
        "## Accepted changes", "",
    ]
    accepted = sorted((s for s in session.suggestions.values() if s["status"] == "accepted"), key=lambda s: (s["file"], s["start_line"]))
    if not accepted:
        lines.append("_None._")
    for s in accepted:
        lines.append(f"### {s['title']} - `{s['file']}` lines {s['start_line']}-{s['end_line']} (risk: {s['risk']})")
        lines.append("")
        lines.append(s["summary"])
        for c in s["changes"]:
            lines.append(f"- {c}")
        for n in s["risk_notes"]:
            lines.append(f"- Risk note: {n}")
        lines.append("")
    lines += ["## All issues", ""]
    for i in sorted(issues_sorted(session.issues), key=lambda i: (i["file"], i["line"])):
        lines.append(f"- `{i['file']}:{i['line']}` [{CATEGORIES.get(i['category'], i['category'])}, {i['severity']}] {i['title']}")
    return "\n".join(lines) + "\n"


def issues_sorted(issues: list[dict]) -> list[dict]:
    order = {"high": 0, "medium": 1, "low": 2}
    return sorted(issues, key=lambda i: (order.get(i["severity"], 3), i["file"], i["line"]))
