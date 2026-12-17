"""HTTP API + static web UI for the Code Cleanup Agent."""
from __future__ import annotations

import re
import shutil
from pathlib import Path

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from .config import Settings, settings
from .ingest import IngestError, extract_zip, language_for, save_uploaded_files, sanitize_relpath
from .quick import QuickCleanError, quick_clean
from .refactor.ai_refactor import make_refactorer
from .sessions import (
    ReviewError, Session, SessionStore, build_output_zip, bulk_status, combined_patch, dashboard,
    file_diff, issues_sorted, report_markdown, run_analysis, set_status, start_ai_job, start_test_job,
    verification_status,
)

WEB_DIR = Path(__file__).resolve().parent.parent / "web"


class StatusBody(BaseModel):
    status: str


class BulkBody(BaseModel):
    status: str
    file: str | None = None
    max_risk: str = "low"
    source: str | None = None


class QuickBody(BaseModel):
    code: str
    filename: str


class RefactorBody(BaseModel):
    function_ids: list[str] | None = None
    limit: int | None = None


def create_app(cfg: Settings = settings, refactorer_factory=None) -> FastAPI:
    app = FastAPI(title="Code Cleanup Agent")
    store = SessionStore(cfg)
    store.cleanup_expired()
    app.state.store = store
    app.state.cfg = cfg

    @app.middleware("http")
    async def limit_upload_size(request: Request, call_next):
        if request.url.path == "/api/upload":
            length = request.headers.get("content-length")
            if length is None or not length.isdigit():
                return JSONResponse({"detail": "Upload must declare its size (Content-Length)."}, status_code=411)
            if int(length) > cfg.max_upload_bytes + 1024 * 1024:
                return JSONResponse(
                    {"detail": f"Upload is larger than the {cfg.max_upload_bytes // (1024 * 1024)} MB limit."},
                    status_code=413)
        elif request.url.path == "/api/quick-clean":
            length = request.headers.get("content-length")
            if length is None or not length.isdigit() or int(length) > 1024 * 1024:
                return JSONResponse({"detail": "Pasted code is too large; upload it as a file instead."}, status_code=413)
        response = await call_next(request)
        if not request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-cache"  # always serve the current UI
        return response

    @app.exception_handler(ReviewError)
    async def review_error(_, exc: ReviewError):
        return JSONResponse({"detail": str(exc)}, status_code=exc.status)

    def get_session(sid: str) -> Session:
        s = store.get(sid)
        if s is None:
            raise HTTPException(404, "Project not found (it may have expired).")
        return s

    @app.get("/api/config")
    def config():
        return {
            "ai_available": cfg.ai_available, "ai_provider": cfg.ai_provider, "ai_model": cfg.active_model, "ai_max_functions": cfg.ai_max_functions,
            "test_execution": cfg.allow_test_execution,
            "max_upload_mb": cfg.max_upload_bytes // (1024 * 1024),
            "languages": ["Python", "JavaScript", "TypeScript", "Java", "PHP"],
        }

    @app.post("/api/upload")
    async def upload(files: list[UploadFile] = File(...), paths: list[str] | None = Form(None)):
        if not files:
            raise HTTPException(400, "No files uploaded.")
        session = store.new()
        incoming = session.dir / "incoming"
        incoming.mkdir()
        try:
            saved: list[tuple[str, Path]] = []
            total = 0
            for idx, up in enumerate(files):
                name = (paths[idx] if paths and idx < len(paths) and paths[idx] else up.filename) or f"file{idx}"
                tmp = incoming / f"{idx}.bin"
                with open(tmp, "wb") as out:
                    while chunk := await up.read(1024 * 1024):
                        total += len(chunk)
                        if total > cfg.max_upload_bytes:
                            raise IngestError(f"Upload is larger than the {cfg.max_upload_bytes // (1024 * 1024)} MB limit.")
                        out.write(chunk)
                saved.append((name, tmp))

            zips = [n for n, _ in saved if n.lower().endswith(".zip")]
            if zips and len(saved) > 1:
                raise IngestError("Upload either one .zip archive or individual source files, not both.")
            if zips:
                shutil.move(str(saved[0][1]), session.upload_zip)
                result = extract_zip(session.upload_zip, session.root, cfg)
                session.source = "zip"
                session.name = re.sub(r"[^\w.\- ]", "_", Path(zips[0].replace("\\", "/")).stem)[:80] or "project"
            else:
                result = save_uploaded_files(saved, session.root, cfg)
                session.source = "files"
                first = sanitize_relpath(saved[0][0]) or "files"
                session.name = first.split("/")[0] if "/" in first else "uploaded-files"
            supported = [f for f in result.files if language_for(f)]
            if not supported:
                raise IngestError(
                    "No supported source files found (supported: .py, .js, .jsx, .mjs, .cjs, .ts, .tsx, .java, .php).")
            run_analysis(session, result, cfg)
        except IngestError as exc:
            store.discard(session)
            raise HTTPException(400, str(exc))
        except Exception:
            store.discard(session)
            raise
        finally:
            shutil.rmtree(incoming, ignore_errors=True)
        return {"session_id": session.id, "dashboard": dashboard(session)}

    def session_view(s: Session) -> dict:
        with s.lock:
            sugs = sorted(s.suggestions.values(), key=lambda x: (x["file"], x["start_line"], x["source"]))
            return {
                "id": s.id, "name": s.name, "created": s.created, "source": s.source,
                "dashboard": dashboard(s), "files": s.files, "issues": issues_sorted(s.issues),
                "functions": s.functions, "suggestions": sugs, "skipped": s.skipped,
                "excluded_dirs": s.excluded_dirs, "test_suites": s.test_suites,
                "ai_job": s.ai_job, "test_job": s.test_job,
                "verification": verification_status(s, cfg),
            }

    @app.get("/api/sessions/{sid}")
    def get_session_view(sid: str):
        return session_view(get_session(sid))

    @app.get("/api/sessions/{sid}/status")
    def status(sid: str):
        s = get_session(sid)
        with s.lock:
            return {"ai_job": s.ai_job, "test_job": s.test_job, "suggestions": len(s.suggestions)}

    @app.get("/api/sessions/{sid}/file")
    def get_file(sid: str, path: str):
        s = get_session(sid)
        rec = next((f for f in s.files if f["path"] == path and f["status"] in ("analyzed", "parse_error")), None)
        if rec is None:
            raise HTTPException(404, "File not available.")
        src = s.source_text(path)
        if src is None:
            raise HTTPException(404, "File not readable.")
        return {"path": path, "language": rec["language"], "text": src.text.replace("\r\n", "\n")}

    @app.post("/api/quick-clean")
    def quick(body: QuickBody):
        refactorer = None
        if cfg.ai_available:
            refactorer = refactorer_factory(cfg) if refactorer_factory else make_refactorer(cfg)
        try:
            result = quick_clean(body.code, body.filename, cfg, refactorer)
        except QuickCleanError as exc:
            raise HTTPException(exc.status, str(exc)) from exc
        result["ai_provider"] = cfg.ai_provider
        result["ai_model"] = cfg.active_model
        return result

    @app.post("/api/sessions/{sid}/refactor")
    def refactor(sid: str, body: RefactorBody):
        s = get_session(sid)
        if not cfg.ai_available:
            raise HTTPException(400, "AI refactoring is not configured: set GROQ_API_KEY (free) or ANTHROPIC_API_KEY on the server. "
                                     "Rule-based suggestions are still available.")
        refactorer = refactorer_factory(cfg) if refactorer_factory else make_refactorer(cfg)
        limit = max(1, min(body.limit or cfg.ai_max_functions, 50))
        return start_ai_job(s, cfg, body.function_ids, limit, refactorer)

    @app.post("/api/sessions/{sid}/suggestions/bulk")
    def bulk(sid: str, body: BulkBody):
        s = get_session(sid)
        if body.max_risk not in ("safe", "low", "medium", "high"):
            raise HTTPException(400, "max_risk must be safe, low, medium or high")
        return bulk_status(s, body.status, body.file, body.max_risk, body.source)

    @app.post("/api/sessions/{sid}/suggestions/{sug_id}")
    def review(sid: str, sug_id: str, body: StatusBody):
        return set_status(get_session(sid), sug_id, body.status)

    @app.get("/api/sessions/{sid}/diff")
    def diff(sid: str, path: str, mode: str = "accepted"):
        s = get_session(sid)
        statuses = ("accepted",) if mode == "accepted" else ("accepted", "pending")
        return {"path": path, "diff": file_diff(s, path, statuses)}

    @app.post("/api/sessions/{sid}/tests/run")
    def run_tests(sid: str):
        return start_test_job(get_session(sid), cfg)

    def _attachment(name: str) -> dict:
        return {"Content-Disposition": f'attachment; filename="{name}"'}

    @app.get("/api/sessions/{sid}/download/zip")
    def download_zip(sid: str):
        s = get_session(sid)
        out = s.dir / "cleaned.zip"
        build_output_zip(s, out)
        return FileResponse(out, media_type="application/zip", filename=f"{s.name}-cleaned.zip")

    @app.get("/api/sessions/{sid}/download/patch")
    def download_patch(sid: str):
        s = get_session(sid)
        return PlainTextResponse(combined_patch(s) or "# No accepted changes.\n",
                                 headers=_attachment(f"{s.name}-cleanup.patch"))

    @app.get("/api/sessions/{sid}/download/report")
    def download_report(sid: str):
        s = get_session(sid)
        return PlainTextResponse(report_markdown(s, cfg), media_type="text/markdown",
                                 headers=_attachment(f"{s.name}-cleanup-report.md"))

    if WEB_DIR.exists():
        app.mount("/", StaticFiles(directory=WEB_DIR, html=True), name="web")
    return app


app = create_app()
