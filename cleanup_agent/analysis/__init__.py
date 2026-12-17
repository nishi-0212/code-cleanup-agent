"""Project-level analysis: runs per-language analyzers and cross-file checks."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from ..config import Settings
from ..ingest import language_for, read_source
from ..models import FunctionInfo, Issue
from ..textutil import split_lines
from .duplicates import find_duplicate_blocks, find_repeated_logic
from .generic_analyzer import analyze_cfamily
from .python_analyzer import analyze_python


@dataclass
class ProjectAnalysis:
    files: list[dict] = field(default_factory=list)  # per-file records
    functions: list[FunctionInfo] = field(default_factory=list)
    issues: list[Issue] = field(default_factory=list)
    sources: dict[str, tuple[str, str]] = field(default_factory=dict)  # path -> (lang, text)


def analyze_file(path: str, text: str, lang: str, cfg: Settings):
    if lang == "python":
        return analyze_python(path, text, cfg)
    return analyze_cfamily(path, text, lang, cfg)


def analyze_project(root: Path, rel_files: list[str], cfg: Settings) -> ProjectAnalysis:
    pa = ProjectAnalysis()
    analyzed = 0
    for rel in sorted(rel_files):
        lang = language_for(rel)
        record = {"path": rel, "language": lang, "status": "analyzed", "reason": None, "lines": 0, "issues": 0}
        if lang is None:
            record.update(status="skipped", reason="unsupported file type")
            pa.files.append(record)
            continue
        if analyzed >= cfg.max_analyzed_files:
            record.update(status="skipped", reason="file limit reached")
            pa.files.append(record)
            continue
        src, reason = read_source(root / rel, cfg.max_analyzed_file_bytes)
        if src is None:
            record.update(status="skipped", reason=reason)
            pa.files.append(record)
            continue
        analyzed += 1
        record["lines"] = len(split_lines(src.text))
        try:
            fa = analyze_file(rel, src.text, lang, cfg)
        except RecursionError:
            record.update(status="skipped", reason="too deeply nested to analyze")
            pa.files.append(record)
            continue
        if not fa.parse_ok:
            record["status"] = "parse_error"
        pa.functions.extend(fa.functions)
        pa.issues.extend(fa.issues)
        pa.sources[rel] = (lang, src.text)
        pa.files.append(record)

    pa.issues.extend(find_duplicate_blocks(pa.sources, cfg.duplicate_min_lines))
    texts = {p: split_lines(t) for p, (_, t) in pa.sources.items()}
    pa.issues.extend(find_repeated_logic(pa.functions, texts))

    # attach issues to enclosing functions (for AI target selection), dedupe ids
    by_file: dict[str, list[FunctionInfo]] = {}
    for f in pa.functions:
        by_file.setdefault(f.file, []).append(f)
    seen = set()
    unique = []
    for issue in pa.issues:
        if issue.id in seen:
            continue
        seen.add(issue.id)
        if issue.function_id is None:
            enclosing = [f for f in by_file.get(issue.file, []) if f.start_line <= issue.line and issue.end_line <= f.end_line]
            if enclosing:
                issue.function_id = min(enclosing, key=lambda f: f.length).id
        unique.append(issue)
    pa.issues = unique
    counts: dict[str, int] = {}
    for i in pa.issues:
        counts[i.file] = counts.get(i.file, 0) + 1
    for rec in pa.files:
        rec["issues"] = counts.get(rec["path"], 0)
    return pa
