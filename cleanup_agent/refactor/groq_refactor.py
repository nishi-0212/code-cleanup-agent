"""AI refactoring through Groq's OpenAI-compatible chat API (works with a free GROQ_API_KEY).

Same contract as the Claude refactorer: one request per function, a structured
RefactorProposal back, then the same static validation and human review.
Free-tier keys have low tokens-per-minute limits, so prompts are kept smaller,
requests run one at a time, and 429 responses are retried after the advised wait.
"""
from __future__ import annotations

import json
import os
import time

import httpx
from pydantic import ValidationError

from ..config import Settings
from ..models import FunctionInfo, Issue
from .ai_refactor import (AIError, RefactorProposal, SNIPPET_SYSTEM_PROMPT, SYSTEM_PROMPT, build_prompt,
                          build_snippet_prompt)

GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
FULL_FILE_LINE_LIMIT = 300
CONTEXT_LINES = 40
MAX_RETRIES = 4
MAX_RETRY_WAIT = 60.0

_STR = {"type": "string"}
PROPOSAL_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["no_change", "refactored_code", "summary", "issue_explanations", "changes",
                 "behavior_change_risk", "risk_notes"],
    "properties": {
        "no_change": {"type": "boolean"},
        "refactored_code": _STR,
        "summary": _STR,
        "issue_explanations": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["issue_id", "explanation", "how_fixed"],
                "properties": {"issue_id": _STR, "explanation": _STR, "how_fixed": _STR},
            },
        },
        "changes": {"type": "array", "items": _STR},
        "behavior_change_risk": {"type": "string", "enum": ["none", "low", "medium", "high"]},
        "risk_notes": {"type": "array", "items": _STR},
    },
}

JSON_INSTRUCTIONS = """

Respond with a single JSON object only (no markdown fences), with exactly these keys:
- "no_change": boolean
- "refactored_code": string, the complete replacement text for the target line range (no line-number prefixes)
- "summary": string
- "issue_explanations": array of {"issue_id": string, "explanation": string, "how_fixed": string}
- "changes": array of strings
- "behavior_change_risk": one of "none", "low", "medium", "high"
- "risk_notes": array of strings"""

STRICT_SCHEMA_PREFIXES = ("openai/gpt-oss",)


class GroqRefactorer:
    def __init__(self, cfg: Settings, client: httpx.Client | None = None, api_key: str | None = None) -> None:
        self.cfg = cfg
        self.model = cfg.groq_model
        self.api_key = api_key or os.environ.get("GROQ_API_KEY", "")
        self.client = client or httpx.Client(timeout=httpx.Timeout(180.0, connect=15.0))
        self.max_concurrency = 1  # free-tier token-per-minute limits
        self.use_schema = self.model.startswith(STRICT_SCHEMA_PREFIXES)

    def _body(self, prompt: str, system: str = SYSTEM_PROMPT) -> dict:
        body = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system + JSON_INSTRUCTIONS},
                {"role": "user", "content": prompt},
            ],
            "temperature": 0.1,
            "max_completion_tokens": 8192,
        }
        if self.use_schema:
            body["response_format"] = {"type": "json_schema", "json_schema": {
                "name": "refactor_proposal", "strict": True, "schema": PROPOSAL_SCHEMA}}
        else:
            body["response_format"] = {"type": "json_object"}
        if self.model.startswith("openai/gpt-oss"):
            body["reasoning_effort"] = "medium"
        return body

    def _post(self, body: dict) -> dict:
        headers = {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"}
        for attempt in range(MAX_RETRIES + 1):
            try:
                r = self.client.post(GROQ_URL, headers=headers, json=body)
            except httpx.HTTPError as exc:
                raise AIError("Could not reach the Groq API (network error).") from exc
            if r.status_code == 429 and attempt < MAX_RETRIES:
                time.sleep(_retry_wait(r, attempt))
                continue
            if r.status_code >= 500 and attempt < MAX_RETRIES:
                time.sleep(2 ** attempt)
                continue
            break
        if r.status_code == 200:
            return r.json()
        detail = _error_message(r)
        if r.status_code == 401:
            raise AIError("Groq authentication failed - check GROQ_API_KEY.")
        if r.status_code == 404 or "decommissioned" in detail or "does not exist" in detail:
            raise AIError(f"Groq model '{self.model}' is not available. Set CLEANUP_GROQ_MODEL to a current model. ({detail})")
        if r.status_code == 429:
            raise AIError("Groq rate limit reached (free tier). Wait a minute and run AI refactoring again for the rest.")
        if r.status_code == 413:
            raise AIError("This code is too large for the Groq request limit.")
        raise AIError(f"Groq API error ({r.status_code}): {detail}")

    def propose(self, path: str, lang: str, text: str, fn: FunctionInfo, issues: list[Issue]) -> RefactorProposal:
        prompt = build_prompt(path, lang, text, fn, issues, FULL_FILE_LINE_LIMIT, CONTEXT_LINES)
        return self._complete(self._body(prompt))

    def clean_snippet(self, path: str, lang: str, text: str, issues: list[Issue]) -> RefactorProposal:
        return self._complete(self._body(build_snippet_prompt(path, lang, text, issues), SNIPPET_SYSTEM_PROMPT))

    def _complete(self, body: dict) -> RefactorProposal:
        data = self._post(body)
        try:
            choice = data["choices"][0]
            content = choice["message"].get("content") or ""
        except (KeyError, IndexError, TypeError) as exc:
            raise AIError("Groq returned an unexpected response.") from exc
        if choice.get("finish_reason") == "length":
            raise AIError("The proposal was too long and got cut off.")
        return parse_proposal(content)


def parse_proposal(content: str) -> RefactorProposal:
    raw = content.strip()
    if raw.startswith("```"):
        raw = raw.split("\n", 1)[1] if "\n" in raw else ""
        raw = raw.rsplit("```", 1)[0]
    start, end = raw.find("{"), raw.rfind("}")
    if start < 0 or end < start:
        raise AIError("The model returned an unreadable proposal.")
    try:
        return RefactorProposal.model_validate(json.loads(raw[start:end + 1]))
    except (json.JSONDecodeError, ValidationError) as exc:
        raise AIError("The model returned an unreadable proposal.") from exc


def _retry_wait(r: httpx.Response, attempt: int) -> float:
    try:
        return min(MAX_RETRY_WAIT, max(1.0, float(r.headers.get("retry-after", ""))))
    except ValueError:
        return min(MAX_RETRY_WAIT, 5.0 * (attempt + 1))


def _error_message(r: httpx.Response) -> str:
    try:
        return str(r.json().get("error", {}).get("message", "")) or r.text[:300]
    except (ValueError, AttributeError):
        return r.text[:300]
