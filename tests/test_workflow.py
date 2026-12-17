"""End-to-end workflow through the HTTP API, with a fake AI model."""
import dataclasses
import io
import zipfile

from fastapi.testclient import TestClient

from cleanup_agent.app import create_app
from cleanup_agent.refactor.ai_refactor import RefactorProposal
from conftest import make_zip, sample_zip, wait_for

GOOD_CALC = '''def calcTotal(items, discount_code, customer_type, country, express, gift_wrap):
    total = sum(_line_total(item, customer_type) for item in items if item["qty"] > 0 and item["price"] > 0)
    total = _apply_discount(total, discount_code)
    total = _apply_tax(total, country)
    if express:
        total += 15
    if gift_wrap:
        total += 5
    return round(total, 2)


def _line_total(item, customer_type):
    is_book = item.get("category") == "books"
    if customer_type == "vip":
        factor = 0.8 if is_book else 0.9
    else:
        factor = 0.95 if is_book else 1
    return item["price"] * item["qty"] * factor


def _apply_discount(total, discount_code):
    if discount_code == "SAVE10":
        return total - total * 0.1
    if discount_code == "SAVE20":
        return total - total * 0.2
    if discount_code == "HALF":
        return total / 2
    return total


def _apply_tax(total, country):
    rates = {"UK": TAX_RATE, "DE": 0.19, "FR": 0.2}
    if country in rates:
        return total + total * rates[country]
    return total
'''

# Subtly wrong: drops the 'HALF' discount -> a behavior change the tests must catch.
BROKEN_CALC = GOOD_CALC.replace('''    if discount_code == "HALF":
        return total / 2
''', "")


class FakeRefactorer:
    """Stands in for Claude: returns canned proposals keyed by function name."""

    def __init__(self, proposals):
        self.proposals = proposals
        self.calls = []

    def propose(self, path, lang, text, fn, issues):
        self.calls.append(fn.qualname)
        code, risk = self.proposals.get(fn.qualname, (None, "none"))
        if code is None:
            return RefactorProposal(no_change=True, refactored_code="", summary="Nothing safe to change.",
                                    issue_explanations=[], changes=[], behavior_change_risk="none", risk_notes=[])
        return RefactorProposal(
            no_change=False, refactored_code=code, summary=f"Refactored {fn.qualname}.",
            issue_explanations=[{"issue_id": i.id, "explanation": i.message, "how_fixed": "split up"} for i in issues],
            changes=["Extracted helpers"], behavior_change_risk=risk, risk_notes=[],
        )


def client_for(cfg, proposals, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    fake = FakeRefactorer(proposals)
    app = create_app(cfg, refactorer_factory=lambda _cfg: fake)
    return TestClient(app), fake


def upload(c, data=None, name="messy_shop.zip"):
    r = c.post("/api/upload", files={"files": (name, data or sample_zip(), "application/zip")})
    assert r.status_code == 200, r.text
    return r.json()["session_id"]


def run_ai(c, sid):
    r = c.post(f"/api/sessions/{sid}/refactor", json={"limit": 30})
    assert r.status_code == 200, r.text
    wait_for(lambda: c.get(f"/api/sessions/{sid}/status").json()["ai_job"]["status"] != "running")
    return c.get(f"/api/sessions/{sid}").json()


def test_full_workflow_without_tests(cfg, monkeypatch):
    c, fake = client_for(cfg, {
        "calcTotal": (GOOD_CALC, "low"),
        "save_report": ("def save_report(lines, path:\n    pass\n", "none"),  # syntax error
        "load_orders": ("def load_orders(path, encoding='utf-8'):\n    with open(path) as f:\n        return json.loads(f.read())\n", "low"),
    }, monkeypatch)
    sid = upload(c)
    view = run_ai(c, sid)
    assert "calcTotal" in fake.calls
    ai = {s["symbol"]: s for s in view["suggestions"] if s["source"] == "ai"}
    assert ai["calcTotal"]["status"] == "pending" and ai["calcTotal"]["validation"]["syntax_ok"]
    assert ai["save_report"]["status"] == "invalid"
    assert ai["load_orders"]["risk"] == "high" and ai["load_orders"]["may_break"]  # signature changed
    assert any("Signature changed" in n for n in ai["load_orders"]["risk_notes"])

    # invalid proposals can never be accepted
    r = c.post(f"/api/sessions/{sid}/suggestions/{ai['save_report']['id']}", json={"status": "accepted"})
    assert r.status_code == 409

    assert c.post(f"/api/sessions/{sid}/suggestions/{ai['calcTotal']['id']}", json={"status": "accepted"}).status_code == 200
    rule = next(s for s in view["suggestions"] if s["source"] == "rule" and s["file"] == "shop/orders.py" and s["start_line"] == 1)
    assert c.post(f"/api/sessions/{sid}/suggestions/{rule['id']}", json={"status": "accepted"}).status_code == 200

    view = c.get(f"/api/sessions/{sid}").json()
    assert view["dashboard"]["files_modified"] == 1
    assert view["verification"]["level"] == "unverified"
    assert "NOT been verified" in view["verification"]["message"]

    patch = c.get(f"/api/sessions/{sid}/download/patch").text
    assert "+def _apply_tax(total, country):" in patch and "-import os" in patch

    z = zipfile.ZipFile(io.BytesIO(c.get(f"/api/sessions/{sid}/download/zip").content))
    names = z.namelist()
    assert "messy_shop/shop/orders.py" in names and "messy_shop/web/cart.js" in names
    new_orders = z.read("messy_shop/shop/orders.py").decode()
    assert "_apply_discount" in new_orders and "import os\n" not in new_orders
    assert z.read("messy_shop/web/cart.js") == (cfg.data_dir / "sessions" / sid / "original" / "web" / "cart.js").read_bytes()

    # the original upload and extracted copy are untouched
    orig = (cfg.data_dir / "sessions" / sid / "original" / "shop" / "orders.py").read_text()
    assert orig.startswith("import os\n") and "def calcTotal(items" in orig
    report = c.get(f"/api/sessions/{sid}/download/report").text
    assert "Refactor 'calcTotal'" in report


def test_overlapping_changes_conflict(cfg, monkeypatch):
    c, _ = client_for(cfg, {"calcTotal": (GOOD_CALC, "low")}, monkeypatch)
    sid = upload(c)
    view = run_ai(c, sid)
    ai = next(s for s in view["suggestions"] if s["symbol"] == "calcTotal")
    assert c.post(f"/api/sessions/{sid}/suggestions/{ai['id']}", json={"status": "accepted"}).status_code == 200
    # a second, overlapping proposal for the same lines
    view2 = c.post(f"/api/sessions/{sid}/refactor", json={"function_ids": [ai["id"]]})
    assert view2.status_code in (200, 400)
    from cleanup_agent.sessions import set_status, ReviewError
    s = c.app.state.store.get(sid)
    clone = dict(ai, id="clone", status="pending")
    s.suggestions["clone"] = clone
    try:
        set_status(s, "clone", "accepted")
        raise AssertionError("expected conflict")
    except ReviewError as exc:
        assert exc.status == 409


def test_tests_before_and_after_detect_regression(cfg, monkeypatch):
    cfg = dataclasses.replace(cfg, allow_test_execution=True)
    c, _ = client_for(cfg, {"calcTotal": (BROKEN_CALC, "low")}, monkeypatch)
    sid = upload(c)
    view = run_ai(c, sid)
    sug = next(s for s in view["suggestions"] if s["symbol"] == "calcTotal")
    c.post(f"/api/sessions/{sid}/suggestions/{sug['id']}", json={"status": "accepted"})
    assert c.post(f"/api/sessions/{sid}/tests/run").status_code == 200
    wait_for(lambda: c.get(f"/api/sessions/{sid}/status").json()["test_job"]["status"] != "running", timeout=180)
    view = c.get(f"/api/sessions/{sid}").json()
    job = view["test_job"]
    assert job["status"] == "done", job
    py = next(r for r in job["suites"] if r["suite"] == "pytest")
    assert py["before"]["counts"]["passed"] == 5
    assert py["comparison"]["verdict"] == "regressions"
    assert any("test_half_price_de" in t for t in py["comparison"]["regressions"])
    node = next(r for r in job["suites"] if r["suite"] == "node:web")
    assert node["comparison"]["verdict"] == "no_regressions" and node["before"]["counts"]["passed"] == 2
    assert view["verification"]["level"] == "failed"

    # rejecting the bad change makes the results stale until re-run
    c.post(f"/api/sessions/{sid}/suggestions/{sug['id']}", json={"status": "rejected"})
    assert c.get(f"/api/sessions/{sid}").json()["verification"]["level"] == "stale"


def test_test_execution_disabled_by_default(cfg, monkeypatch):
    c, _ = client_for(cfg, {}, monkeypatch)
    sid = upload(c)
    r = c.post(f"/api/sessions/{sid}/tests/run")
    assert r.status_code == 403


def test_upload_errors(cfg, monkeypatch):
    c, _ = client_for(cfg, {}, monkeypatch)
    r = c.post("/api/upload", files={"files": ("bad.zip", b"nope", "application/zip")})
    assert r.status_code == 400 and "not a valid ZIP" in r.json()["detail"]
    r = c.post("/api/upload", files={"files": ("x.zip", make_zip({"a.txt": "hi", "img.png": b"\x89PNG"}), "application/zip")})
    assert r.status_code == 400 and "No supported source files" in r.json()["detail"]
    assert not any((cfg.data_dir / "sessions").iterdir())  # failed uploads leave nothing behind


def test_individual_files_upload(cfg, monkeypatch):
    c, _ = client_for(cfg, {}, monkeypatch)
    r = c.post("/api/upload", files=[
        ("files", ("util.py", b"import os\n\ndef f():\n    return 1\n", "text/plain")),
        ("files", ("notes.txt", b"hello", "text/plain")),
    ], data={"paths": ["pkg/util.py", "notes.txt"]})
    assert r.status_code == 200
    sid = r.json()["session_id"]
    view = c.get(f"/api/sessions/{sid}").json()
    assert [f["path"] for f in view["files"] if f["status"] == "analyzed"] == ["pkg/util.py"]
    sug = view["suggestions"][0]
    c.post(f"/api/sessions/{sid}/suggestions/{sug['id']}", json={"status": "accepted"})
    z = zipfile.ZipFile(io.BytesIO(c.get(f"/api/sessions/{sid}/download/zip").content))
    assert z.read("pkg/util.py") == b"\ndef f():\n    return 1\n" and z.read("notes.txt") == b"hello"


def test_ai_disabled_without_key(cfg, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    c = TestClient(create_app(cfg))
    assert c.get("/api/config").json()["ai_available"] is False
    sid = upload(c)
    r = c.post(f"/api/sessions/{sid}/refactor", json={})
    assert r.status_code == 400 and "GROQ_API_KEY" in r.json()["detail"]


def test_pasted_snippet_is_analyzed(cfg):
    """The 'paste code' box uploads the text as a single file."""
    c = TestClient(create_app(cfg))
    code = b"import os\n\ndef f(x):\n    try:\n        return int(x)\n    except:\n        return 0\n"
    r = c.post("/api/upload", files=[("files", ("snippet.py", code, "text/plain"))], data={"paths": "snippet.py"})
    assert r.status_code == 200, r.text
    view = c.get(f"/api/sessions/{r.json()['session_id']}").json()
    cats = {i["category"] for i in view["issues"]}
    assert "unused_import" in cats and "error_handling" in cats
