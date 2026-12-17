"""AI-powered, behavior-preserving refactoring of individual functions with Claude.

One request per function. The model returns a structured proposal that replaces
exactly the function's line range; the result is then validated statically
(see validate.py) before a human reviews it.
"""
from __future__ import annotations

from typing import Literal

import anthropic
from pydantic import BaseModel, Field

from ..config import Settings
from ..models import FunctionInfo, Issue
from ..textutil import split_lines

LANG_NAMES = {"python": "Python", "javascript": "JavaScript", "typescript": "TypeScript", "java": "Java", "php": "PHP"}
FULL_FILE_LINE_LIMIT = 1200
CONTEXT_LINES = 120


class IssueExplanation(BaseModel):
    issue_id: str = Field(description="The id of the issue from the list provided")
    explanation: str = Field(description="What the problem is and why it matters, in plain language (1-2 sentences)")
    how_fixed: str = Field(description="What was changed to fix it, or why it was intentionally left alone")


class RefactorProposal(BaseModel):
    no_change: bool = Field(description="True if no safe, worthwhile improvement exists")
    refactored_code: str = Field(description="Complete replacement text for the target line range")
    summary: str = Field(description="One short paragraph, plain language, describing the refactoring")
    issue_explanations: list[IssueExplanation]
    changes: list[str] = Field(description="Short bullet points: what changed and why")
    behavior_change_risk: Literal["none", "low", "medium", "high"]
    risk_notes: list[str] = Field(description="Anything that could behave differently or needs a human check")


SYSTEM_PROMPT = """You are a meticulous senior software engineer working inside an automated code-cleanup tool. \
You refactor one function at a time. Your output replaces exactly one line range of one file, and a human reviews \
it as a diff before it is applied. The original project is never overwritten.

The overriding goal is to improve readability and maintainability WITHOUT changing behavior or business logic.

Rules:
1. Preserve behavior exactly: same results for the same inputs, same side effects in the same order, same exceptions \
and error types, same return types. Do not reorder floating-point arithmetic or change rounding.
2. Keep the target function's name, parameters (names, order, defaults), decorators/annotations and visibility. Do not \
rename any function, method, class or module-level name. Local variables may be renamed for clarity.
3. You may introduce new private helper functions (Python: leading underscore; JS/TS: not exported; Java/PHP: private \
methods when inside a class) inside the replacement text, placed directly before or after the target function at the \
same indentation level.
4. Do not add, remove or change imports, and use only names that already exist in the file or are language builtins.
5. The replacement must be valid code in the file's language, use the file's existing indentation style, and contain \
the complete new text for the whole target line range.
6. Address only the listed issues. Do not reformat unrelated code, add narrating comments, or add annotations/docstrings \
unless an issue calls for it.
7. Error handling: only add handling that keeps the function's contract (e.g. add context and re-raise, or raise the \
same exception type with a clearer message). Never silently swallow errors or change what callers receive on success.
8. If an issue cannot be fixed without changing behavior or the public API (for example renaming a public function or \
reducing its parameter count), leave it, explain why in its how_fixed, and mention it in risk_notes.
9. If no worthwhile safe improvement exists, set no_change to true and return the original code unchanged.

Explanations are read by developers of all levels: use simple, concrete language. Be honest in \
behavior_change_risk: "none" only when you are certain behavior is identical."""


SNIPPET_SYSTEM_PROMPT = """You are a meticulous senior software engineer. A developer pasted a short piece of code and \
wants a cleaned-up version shown side by side with the original. Return the COMPLETE cleaned code.

The overriding goal is to improve readability and maintainability WITHOUT changing behavior or business logic.

Rules:
1. Preserve behavior exactly: same results for the same inputs, same side effects in the same order, same exceptions \
and error types, same return types. Do not reorder floating-point arithmetic or change rounding.
2. Keep the names and parameters (names, order, defaults) of every function, method and class, because other code may \
call them. Local variables may be renamed for clarity.
3. You may remove unused imports and unused local variables, flatten nesting with early returns/continues, extract \
private helper functions (Python: leading underscore; JS/TS: not exported; Java/PHP: private methods), replace \
duplicated code with a shared helper, and use clearer idioms of the same language.
4. Error handling: never silently swallow errors where the original did not; where the original swallowed them, keep \
that outcome but catch the narrowest reasonable exception type and mention it in risk_notes. Use context managers / \
try-with-resources / finally for resources when that keeps behavior.
5. If fixing an issue would change behavior (for example a mutable default argument, a global, or a public name), leave \
it, explain why in its how_fixed, and mention it in risk_notes.
6. Keep comments that are still accurate. Do not add narrating comments or docstrings everywhere.
7. The result must be valid code in the same language, using the original indentation style. If the snippet is an \
incomplete fragment, clean only what is safe and keep the rest as is.
8. If nothing worthwhile can be improved safely, set no_change to true and return the original code unchanged.

"changes" are short, plain-language bullet points a beginner understands, each saying what changed and why. \
Be honest in behavior_change_risk: "none" only when you are certain behavior is identical."""


def build_snippet_prompt(path: str, lang: str, text: str, issues: list[Issue]) -> str:
    lines = split_lines(text)
    issue_lines = "\n".join(
        f"- [{i.id}] {i.title} (lines {i.line}-{i.end_line}): {i.message}" for i in issues
    ) or "- (static analysis found nothing specific; look for safe readability improvements)"
    return f"""File: {path}
Language: {LANG_NAMES.get(lang, lang)}

Code (line numbers prefixed, not part of the code):
<code>
{_numbered(lines, 1, len(lines)) if lines else ""}</code>

Issues detected by static analysis:
{issue_lines}

Return the complete cleaned code (without line-number prefixes) in refactored_code."""


class AIError(Exception):
    pass


def _numbered(lines: list[str], start: int, end: int) -> str:
    width = len(str(end))
    return "".join(f"{str(n).rjust(width)}| {lines[n - 1]}" for n in range(start, end + 1)).rstrip("\n") + "\n"


def build_prompt(path: str, lang: str, text: str, fn: FunctionInfo, issues: list[Issue],
                 full_file_limit: int = FULL_FILE_LINE_LIMIT, context_lines: int = CONTEXT_LINES) -> str:
    lines = split_lines(text)
    target = "".join(lines[fn.start_line - 1:fn.end_line])
    if len(lines) <= full_file_limit:
        context = _numbered(lines, 1, len(lines))
        context_note = "Full file (line numbers prefixed, not part of the code):"
    else:
        head_end = min(40, len(lines))
        a = max(head_end + 1, fn.start_line - context_lines)
        b = min(len(lines), fn.end_line + context_lines)
        context = _numbered(lines, 1, head_end) + "...\n" + _numbered(lines, a, b)
        context_note = "Excerpt of the file (top of file, then the region around the function):"
    issue_lines = "\n".join(
        f"- [{i.id}] {i.title} (lines {i.line}-{i.end_line}): {i.message}" for i in issues
    )
    return f"""File: {path}
Language: {LANG_NAMES.get(lang, lang)}

{context_note}
<file>
{context}</file>

Target: `{fn.qualname}`, lines {fn.start_line}-{fn.end_line}. Your refactored_code replaces exactly these lines:
<target>
{target}</target>

Issues detected by static analysis in this function:
{issue_lines}

Return the refactored replacement for lines {fn.start_line}-{fn.end_line}."""


class Refactorer:
    """Claude-backed refactorer (used when ANTHROPIC_API_KEY is set and Groq is not preferred)."""

    def __init__(self, cfg: Settings, client: anthropic.Anthropic | None = None) -> None:
        self.cfg = cfg
        self.client = client or anthropic.Anthropic()
        self.max_concurrency = cfg.ai_concurrency

    def propose(self, path: str, lang: str, text: str, fn: FunctionInfo, issues: list[Issue]) -> RefactorProposal:
        return self._request(SYSTEM_PROMPT, build_prompt(path, lang, text, fn, issues))

    def clean_snippet(self, path: str, lang: str, text: str, issues: list[Issue]) -> RefactorProposal:
        return self._request(SNIPPET_SYSTEM_PROMPT, build_snippet_prompt(path, lang, text, issues))

    def _request(self, system: str, prompt: str) -> RefactorProposal:
        kwargs = dict(
            model=self.cfg.ai_model,
            max_tokens=16000,
            thinking={"type": "adaptive"},
            output_config={"effort": self.cfg.ai_effort},
            system=system,
            messages=[{"role": "user", "content": prompt}],
            output_format=RefactorProposal,
        )
        if self.cfg.ai_use_fallbacks:
            # On a safety-classifier decline, the API re-runs the request on a fallback model.
            kwargs.update(betas=["server-side-fallback-2026-07-01"], fallbacks="default")
        try:
            response = self.client.beta.messages.parse(**kwargs)
        except anthropic.AuthenticationError as exc:
            raise AIError("Claude API authentication failed - check ANTHROPIC_API_KEY.") from exc
        except anthropic.PermissionDeniedError as exc:
            raise AIError("The API key lacks permission for this model.") from exc
        except anthropic.NotFoundError as exc:
            raise AIError(f"Model '{self.cfg.ai_model}' was not found.") from exc
        except anthropic.RateLimitError as exc:
            raise AIError("Rate limited by the Claude API (after retries). Try again later.") from exc
        except anthropic.BadRequestError as exc:
            raise AIError(f"The Claude API rejected the request: {exc.message}") from exc
        except anthropic.APIStatusError as exc:
            raise AIError(f"Claude API error ({exc.status_code}).") from exc
        except anthropic.APIConnectionError as exc:
            raise AIError("Could not reach the Claude API (network error).") from exc

        if response.stop_reason == "refusal":
            raise AIError("The model declined to refactor this code.")
        if response.stop_reason == "max_tokens":
            raise AIError("The proposal was too long and got cut off.")
        proposal = response.parsed_output
        if proposal is None:
            raise AIError("The model returned an unreadable proposal.")
        return proposal


def make_refactorer(cfg: Settings):
    """Return the refactorer for the configured provider (Groq preferred when its key is set)."""
    if cfg.ai_provider == "groq":
        from .groq_refactor import GroqRefactorer
        return GroqRefactorer(cfg)
    return Refactorer(cfg)


def pick_targets(functions: list[FunctionInfo], issues: list[Issue], limit: int,
                 only_ids: list[str] | None = None) -> list[tuple[FunctionInfo, list[Issue]]]:
    """Choose the functions that benefit most from refactoring."""
    weights = {"high": 3, "medium": 2, "low": 1}
    ai_categories = {"complexity", "long_function", "deep_nesting", "error_handling", "naming",
                     "repeated_logic", "duplicate_code", "maintainability", "unused_variable"}
    by_fn: dict[str, list[Issue]] = {}
    for i in issues:
        if i.function_id and i.category in ai_categories:
            by_fn.setdefault(i.function_id, []).append(i)
    fns = {f.id: f for f in functions}
    candidates = []
    for fid, fn_issues in by_fn.items():
        fn = fns.get(fid)
        if fn is None or (only_ids and fid not in only_ids):
            continue
        structural = any(i.category in ("complexity", "long_function", "deep_nesting", "repeated_logic",
                                        "duplicate_code", "error_handling") for i in fn_issues)
        if not structural and not only_ids:
            continue  # small cosmetic issues alone aren't worth an AI rewrite
        if fn.length > 400:
            continue  # too large for a single safe replacement
        score = sum(weights.get(i.severity, 1) for i in fn_issues)
        candidates.append((score, fn, fn_issues))
    candidates.sort(key=lambda t: (-t[0], t[1].file, t[1].start_line))
    chosen: list[tuple[FunctionInfo, list[Issue]]] = []
    for _, fn, fn_issues in candidates:
        # never pick overlapping ranges (e.g. a method and a function nested in it)
        if any(c.file == fn.file and c.start_line <= fn.end_line and fn.start_line <= c.end_line for c, _ in chosen):
            continue
        chosen.append((fn, fn_issues))
        if len(chosen) >= limit:
            break
    return chosen
