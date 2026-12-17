"""Safe ingestion of uploaded projects.

Uploaded archives are untrusted. Nothing in them is ever executed here; this
module only copies bytes after validating every entry:

* path traversal ("zip slip"), absolute paths, drive letters and odd characters are rejected
* symlinks and encrypted entries are skipped
* entry count, total uncompressed size, per-file size and compression ratio are capped
  (zip-bomb protection), and the *actual* bytes written are counted, not the header sizes
* dependency / build / VCS folders are not extracted (they are still carried over
  unchanged into the cleaned ZIP, which is rebuilt from the original archive)
"""
from __future__ import annotations

import shutil
import stat
import zipfile
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from .config import Settings

LANG_BY_EXT = {
    ".py": "python",
    ".js": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".jsx": "javascript",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".mts": "typescript",
    ".cts": "typescript",
    ".java": "java",
    ".php": "php",
}

EXCLUDED_DIRS = {
    ".git", ".hg", ".svn", "node_modules", "__pycache__", ".venv", "venv", "env",
    ".tox", ".nox", "dist", "build", ".idea", ".vscode", "vendor", "target",
    ".next", ".nuxt", ".mypy_cache", ".pytest_cache", ".ruff_cache", "coverage",
    ".gradle", "site-packages", "__MACOSX", "bower_components", ".cache",
}

_BAD_CHARS = set('<>:"|?*\x00')


class IngestError(Exception):
    """A user-facing problem with the upload (invalid archive, too large, ...)."""


@dataclass
class IngestResult:
    root: Path
    files: list[str] = field(default_factory=list)  # extracted relative posix paths
    skipped: list[dict] = field(default_factory=list)  # {"path","reason"}
    excluded_dirs: dict[str, int] = field(default_factory=dict)  # dir name -> entries skipped
    entry_map: dict[str, str] = field(default_factory=dict)  # rel path -> archive member name
    strip_prefix: str = ""


def language_for(path: str) -> str | None:
    return LANG_BY_EXT.get(PurePosixPath(path).suffix.lower())


def sanitize_relpath(name: str) -> str | None:
    """Return a safe relative posix path, or None if the name is unsafe."""
    name = name.replace("\\", "/")
    if not name or name.startswith("/") or (len(name) > 1 and name[1] == ":"):
        return None
    parts = []
    for part in name.split("/"):
        if part in ("", "."):
            continue
        if part == ".." or any(c in _BAD_CHARS or ord(c) < 32 for c in part):
            return None
        if part.endswith(" ") or part.endswith("."):
            return None  # Windows silently trims these: a way to alias other paths
        parts.append(part)
    if not parts:
        return None
    return "/".join(parts)


def excluded_component(rel: str) -> str | None:
    for part in rel.split("/")[:-1]:
        if part in EXCLUDED_DIRS or part.endswith(".egg-info"):
            return part
    return None


def _common_prefix(names: list[str]) -> str:
    """GitHub-style archives wrap everything in one top folder; strip it."""
    tops = {n.split("/", 1)[0] for n in names if n}
    if len(tops) != 1:
        return ""
    top = next(iter(tops))
    if all("/" in n for n in names if n != top + "/" and n != top):
        return top + "/"
    return ""


def _within(root: Path, target: Path) -> bool:
    try:
        target.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def extract_zip(zip_path: Path, dest: Path, cfg: Settings) -> IngestResult:
    dest.mkdir(parents=True, exist_ok=True)
    result = IngestResult(root=dest)
    try:
        zf = zipfile.ZipFile(zip_path)
    except zipfile.BadZipFile as exc:
        raise IngestError("The uploaded file is not a valid ZIP archive.") from exc
    except OSError as exc:
        raise IngestError(f"Could not open the archive: {exc}") from exc

    with zf:
        try:
            infos = zf.infolist()
        except Exception as exc:  # corrupt central directory
            raise IngestError("The ZIP archive is corrupt.") from exc
        if len(infos) > cfg.max_archive_entries:
            raise IngestError(
                f"The archive has {len(infos)} entries; the limit is {cfg.max_archive_entries}."
            )
        declared = sum(i.file_size for i in infos)
        if declared > cfg.max_uncompressed_bytes:
            raise IngestError(
                f"The archive expands to {declared // (1024 * 1024)} MB; "
                f"the limit is {cfg.max_uncompressed_bytes // (1024 * 1024)} MB."
            )

        names = [i.filename.replace("\\", "/") for i in infos]
        prefix = _common_prefix(names)
        result.strip_prefix = prefix
        written_total = 0

        for info in infos:
            raw_name = info.filename.replace("\\", "/")
            if info.is_dir():
                continue
            display = raw_name[len(prefix):] if prefix and raw_name.startswith(prefix) else raw_name
            rel = sanitize_relpath(display)
            if rel is None:
                result.skipped.append({"path": raw_name, "reason": "unsafe path (absolute, '..' or invalid characters)"})
                continue
            mode = (info.external_attr >> 16) & 0xFFFF
            if stat.S_ISLNK(mode):
                result.skipped.append({"path": rel, "reason": "symbolic link (not extracted)"})
                continue
            if info.flag_bits & 0x1:
                result.skipped.append({"path": rel, "reason": "encrypted entry"})
                continue
            if rel in result.entry_map:
                result.skipped.append({"path": rel, "reason": "duplicate entry name"})
                continue
            result.entry_map[rel] = info.filename

            excl = excluded_component(rel)
            if excl:
                result.excluded_dirs[excl] = result.excluded_dirs.get(excl, 0) + 1
                continue
            if info.file_size > cfg.max_extract_file_bytes:
                result.skipped.append({"path": rel, "reason": "file too large to extract (kept unchanged in output)"})
                continue
            if (
                info.compress_size > 0
                and info.file_size > 1024 * 1024
                and info.file_size / info.compress_size > cfg.max_compression_ratio
            ):
                raise IngestError(
                    f"Suspicious compression ratio for '{rel}' (possible zip bomb). Upload rejected."
                )

            target = dest / rel
            if not _within(dest, target):
                result.skipped.append({"path": rel, "reason": "path escapes the project folder"})
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            written = 0
            try:
                with zf.open(info) as src, open(target, "wb") as out:
                    while True:
                        chunk = src.read(64 * 1024)
                        if not chunk:
                            break
                        written += len(chunk)
                        written_total += len(chunk)
                        if written > cfg.max_extract_file_bytes or written > info.file_size + 1024:
                            raise IngestError(f"'{rel}' is larger than its header declares. Upload rejected.")
                        if written_total > cfg.max_uncompressed_bytes:
                            raise IngestError("The archive expands beyond the size limit. Upload rejected.")
                        out.write(chunk)
            except IngestError:
                raise
            except (zipfile.BadZipFile, RuntimeError, NotImplementedError, OSError, EOFError) as exc:
                target.unlink(missing_ok=True)
                result.skipped.append({"path": rel, "reason": f"could not extract ({type(exc).__name__})"})
                continue
            result.files.append(rel)
    return result


def save_uploaded_files(items: list[tuple[str, Path]], dest: Path, cfg: Settings) -> IngestResult:
    """Copy individually uploaded files (name may contain a relative folder path)."""
    dest.mkdir(parents=True, exist_ok=True)
    result = IngestResult(root=dest)
    total = 0
    for name, tmp in items:
        rel = sanitize_relpath(name)
        if rel is None:
            result.skipped.append({"path": name, "reason": "unsafe file name"})
            continue
        if excluded_component(rel):
            result.excluded_dirs[excluded_component(rel)] = result.excluded_dirs.get(excluded_component(rel), 0) + 1
            continue
        size = tmp.stat().st_size
        total += size
        if total > cfg.max_uncompressed_bytes:
            raise IngestError("The uploaded files exceed the total size limit.")
        target = dest / rel
        if not _within(dest, target):
            result.skipped.append({"path": rel, "reason": "path escapes the project folder"})
            continue
        if rel in result.files:
            result.skipped.append({"path": rel, "reason": "duplicate file name"})
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(tmp, target)
        result.files.append(rel)
    return result


@dataclass
class SourceText:
    text: str  # content with original newlines preserved
    newline: str
    bom: bool


def read_source(path: Path, max_bytes: int) -> tuple[SourceText | None, str | None]:
    """Read a text source file. Returns (source, skip_reason)."""
    size = path.stat().st_size
    if size > max_bytes:
        return None, f"larger than {max_bytes // 1024} KB analysis limit"
    raw = path.read_bytes()
    if b"\x00" in raw[:8192]:
        return None, "binary content"
    bom = raw.startswith(b"\xef\xbb\xbf")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return None, "not UTF-8 text"
    newline = "\r\n" if "\r\n" in text else "\n"
    return SourceText(text=text, newline=newline, bom=bom), None


def encode_source(text: str, src: SourceText) -> bytes:
    data = text.encode("utf-8")
    return (b"\xef\xbb\xbf" + data) if src.bom else data
