"""Groq provider: request shape, parsing, retries and provider selection (no network)."""
import dataclasses
import json

import httpx
import pytest

from cleanup_agent.models import FunctionInfo, Issue
from cleanup_agent.refactor import groq_refactor
from cleanup_agent.refactor.ai_refactor import AIError, Refactorer, make_refactorer
from cleanup_agent.refactor.groq_refactor import GroqRefactorer, parse_proposal

PROPOSAL = {
    "no_change": False, "refactored_code": "def f(x):\n    return x\n", "summary": "Simplified.",
    "issue_explanations": [{"issue_id": "i1", "explanation": "Too nested.", "how_fixed": "Flattened."}],
    "changes": ["Flattened branches"], "behavior_change_risk": "low", "risk_notes": [],
}
TEXT = "def f(x):\n    if x:\n        return x\n    return x\n"
FN = FunctionInfo(file="a.py", language="python", name="f", qualname="f", start_line=1, end_line=4,
                  params=["x"], complexity=2, nesting=1)
ISSUES = [Issue(file="a.py", line=1, end_line=4, category="deep_nesting", severity="medium",
                title="Deep nesting", message="Nested.", suggestion="Flatten.", id="i1")]


def make(cfg, handler, model="openai/gpt-oss-120b"):
    client = httpx.Client(transport=httpx.MockTransport(handler))
    return GroqRefactorer(dataclasses.replace(cfg, groq_model=model), client=client, api_key="gsk_test")


def ok(content):
    return httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {"content": content}}]})


def test_request_and_parse(cfg):
    seen = {}

    def handler(req):
        seen["auth"] = req.headers["authorization"]
        seen["body"] = json.loads(req.content)
        return ok(json.dumps(PROPOSAL))

    p = make(cfg, handler).propose("a.py", "python", TEXT, FN, ISSUES)
    assert p.refactored_code.startswith("def f") and p.behavior_change_risk == "low"
    assert seen["auth"] == "Bearer gsk_test"
    body = seen["body"]
    assert body["model"] == "openai/gpt-oss-120b"
    assert body["response_format"]["type"] == "json_schema"
    assert "[i1]" in body["messages"][1]["content"]


def test_json_mode_for_other_models(cfg):
    seen = {}

    def handler(req):
        seen["body"] = json.loads(req.content)
        return ok("```json\n" + json.dumps(PROPOSAL) + "\n```")

    p = make(cfg, handler, model="llama-3.3-70b-versatile").propose("a.py", "python", TEXT, FN, ISSUES)
    assert seen["body"]["response_format"] == {"type": "json_object"} and not p.no_change


def test_rate_limit_is_retried(cfg, monkeypatch):
    monkeypatch.setattr(groq_refactor.time, "sleep", lambda s: None)
    calls = []

    def handler(req):
        calls.append(1)
        if len(calls) < 3:
            return httpx.Response(429, headers={"retry-after": "2"}, json={"error": {"message": "slow down"}})
        return ok(json.dumps(PROPOSAL))

    make(cfg, handler).propose("a.py", "python", TEXT, FN, ISSUES)
    assert len(calls) == 3


@pytest.mark.parametrize("status,msg", [(401, "GROQ_API_KEY"), (404, "CLEANUP_GROQ_MODEL"), (500, "Groq API error")])
def test_errors(cfg, monkeypatch, status, msg):
    monkeypatch.setattr(groq_refactor.time, "sleep", lambda s: None)
    r = make(cfg, lambda req: httpx.Response(status, json={"error": {"message": "nope"}}))
    with pytest.raises(AIError, match=msg):
        r.propose("a.py", "python", TEXT, FN, ISSUES)


def test_truncated_and_garbage(cfg):
    cut = make(cfg, lambda req: httpx.Response(200, json={"choices": [{"finish_reason": "length", "message": {"content": "{"}}]}))
    with pytest.raises(AIError, match="cut off"):
        cut.propose("a.py", "python", TEXT, FN, ISSUES)
    with pytest.raises(AIError, match="unreadable"):
        parse_proposal("I cannot do that")


def test_provider_selection(cfg, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    monkeypatch.setenv("GROQ_API_KEY", "gsk_x")
    assert cfg.ai_provider == "groq" and cfg.active_model == cfg.groq_model
    assert isinstance(make_refactorer(cfg), GroqRefactorer)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-x")
    assert cfg.ai_provider == "groq"  # Groq preferred in auto mode
    claude = dataclasses.replace(cfg, ai_provider_pref="anthropic")
    assert claude.ai_provider == "anthropic" and isinstance(make_refactorer(claude), Refactorer)
    monkeypatch.delenv("GROQ_API_KEY")
    assert dataclasses.replace(cfg, ai_provider_pref="groq").ai_provider is None
