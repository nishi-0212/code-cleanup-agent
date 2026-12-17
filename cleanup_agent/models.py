"""Plain data records shared by analyzers, the refactoring engine and the API."""
from __future__ import annotations

import hashlib
from dataclasses import asdict, dataclass, field
from typing import Any

CATEGORIES = {
    "duplicate_code": "Duplicate code",
    "repeated_logic": "Repeated logic",
    "complexity": "Complex function",
    "long_function": "Long function",
    "deep_nesting": "Deep nesting",
    "unused_import": "Unused import",
    "unused_variable": "Unused variable",
    "naming": "Poor naming",
    "error_handling": "Error handling",
    "maintainability": "Maintainability",
    "parse_error": "Could not parse",
}

SEVERITY_ORDER = {"high": 3, "medium": 2, "low": 1}
RISK_ORDER = {"safe": 0, "low": 1, "medium": 2, "high": 3}


def stable_id(*parts: Any) -> str:
    raw = "\x1f".join(str(p) for p in parts)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]


@dataclass
class Issue:
    file: str
    line: int
    end_line: int
    category: str
    severity: str
    title: str
    message: str
    suggestion: str
    symbol: str | None = None
    function_id: str | None = None
    metrics: dict = field(default_factory=dict)
    related: list = field(default_factory=list)  # [{"file","line","end_line"}]
    fixable: bool = False  # a deterministic rule fix exists
    id: str = ""

    def __post_init__(self) -> None:
        if not self.id:
            self.id = stable_id(self.file, self.category, self.line, self.end_line, self.title)

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class FunctionInfo:
    file: str
    language: str
    name: str
    qualname: str
    start_line: int  # first line of the definition (incl. decorators)
    end_line: int
    params: int
    complexity: int
    nesting: int
    id: str = ""

    def __post_init__(self) -> None:
        if not self.id:
            self.id = stable_id(self.file, self.qualname, self.start_line)

    @property
    def length(self) -> int:
        return self.end_line - self.start_line + 1

    def to_dict(self) -> dict:
        d = asdict(self)
        d["length"] = self.length
        return d


@dataclass
class FileAnalysis:
    """What a language analyzer returns for one file."""
    functions: list[FunctionInfo] = field(default_factory=list)
    issues: list[Issue] = field(default_factory=list)
    parse_ok: bool = True
