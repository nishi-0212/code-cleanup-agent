"""Quick clean of pasted code: one request, cleaned code + diff rows back."""
from fastapi.testclient import TestClient

from cleanup_agent.app import create_app
from cleanup_agent.refactor.ai_refactor import AIError, RefactorProposal

MESSY = """import os
import json

def load(p):
    try:
        f = open(p)
        return json.loads(f.read())
    except:
        return None
"""

CLEAN = """import json

def load(p):
    try:
        with open(p) as f:
            return json.loads(f.read())
    except Exception:
        return None
"""


class FakeSnippetAI:
    def __init__(self, code=CLEAN, error=None):
        self.code, self.error, self.calls = code, error, []

    def clean_snippet(self, path, lang, text, issues):
        self.calls.append((path, lang, [i.category for i in issues]))
        if self.error:
            raise AIError(self.error)
        return RefactorProposal(no_change=False, refactored_code=self.code, summary="Tidied up.",
                                issue_explanations=[], changes=["Removed unused import os."],
                                behavior_change_risk="low", risk_notes=["Catches Exception instead of everything."])


def client(cfg, monkeypatch, fake=None):
    if fake is None:
        for k in ("GROQ_API_KEY", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"):
            monkeypatch.delenv(k, raising=False)
    else:
        monkeypatch.setenv("GROQ_API_KEY", "gsk_test")
    return TestClient(create_app(cfg, refactorer_factory=(lambda c: fake) if fake else None))


def test_ai_clean(cfg, monkeypatch):
    fake = FakeSnippetAI()
    r = client(cfg, monkeypatch, fake).post("/api/quick-clean", json={"code": MESSY, "filename": "snippet.py"})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["mode"] == "ai" and d["changed"] and d["cleaned"] == CLEAN
    assert d["risk"] == "low" and d["changes"] == ["Removed unused import os."]
    assert any(row["type"] != "same" for row in d["rows"])
    assert "unused_import" in fake.calls[0][2]


def test_rules_only_without_key(cfg, monkeypatch):
    d = client(cfg, monkeypatch).post("/api/quick-clean", json={"code": MESSY, "filename": "snippet.py"}).json()
    assert d["mode"] == "rules" and d["changed"]
    assert d["cleaned"].startswith("import json\n") and "import os" not in d["cleaned"]
    assert d["issues"] and any(i["fixed"] for i in d["issues"])


def test_ai_failure_falls_back_to_rules(cfg, monkeypatch):
    d = client(cfg, monkeypatch, FakeSnippetAI(error="Groq rate limit reached.")).post(
        "/api/quick-clean", json={"code": MESSY, "filename": "a.py"}).json()
    assert d["mode"] == "rules" and "rate limit" in d["ai_error"] and "import os" not in d["cleaned"]


def test_ai_syntax_error_is_rejected(cfg, monkeypatch):
    d = client(cfg, monkeypatch, FakeSnippetAI(code="def load(p:\n")).post(
        "/api/quick-clean", json={"code": MESSY, "filename": "a.py"}).json()
    assert d["mode"] == "rules" and "syntax" in d["ai_error"]


def test_bad_input(cfg, monkeypatch):
    c = client(cfg, monkeypatch)
    assert c.post("/api/quick-clean", json={"code": "  ", "filename": "a.py"}).status_code == 400
    assert c.post("/api/quick-clean", json={"code": "x = 1", "filename": "a.txt"}).status_code == 400
    assert c.post("/api/quick-clean", json={"code": "x = 1\n" * 900, "filename": "a.py"}).status_code == 413


def test_syntax_error_snippet_not_sent_to_ai(cfg, monkeypatch):
    fake = FakeSnippetAI()
    d = client(cfg, monkeypatch, fake).post("/api/quick-clean", json={"code": "def f(:\n  pass\n", "filename": "a.py"}).json()
    assert not fake.calls and not d["changed"] and "syntax errors" in d["ai_error"]


def test_javascript_snippet(cfg, monkeypatch):
    code = "import { a, b } from './x.js';\nexport function f() { return a(); }\n"
    d = client(cfg, monkeypatch).post("/api/quick-clean", json={"code": code, "filename": "snippet.js"}).json()
    assert d["language"] == "javascript" and "import { a } from './x.js';" in d["cleaned"]
