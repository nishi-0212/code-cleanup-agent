import dataclasses
import io
import stat
import zipfile

import pytest

from cleanup_agent.ingest import IngestError, extract_zip, sanitize_relpath
from conftest import make_zip


def write(tmp_path, data: bytes):
    p = tmp_path / "up.zip"
    p.write_bytes(data)
    return p


def test_zip_slip_and_absolute_paths_are_skipped(tmp_path, cfg):
    z = make_zip({"../evil.py": "x=1", "/abs.py": "x=1", "C:/win.py": "x=1", "ok/a.py": "x=1"})
    res = extract_zip(write(tmp_path, z), tmp_path / "out", cfg)
    assert res.files == ["ok/a.py"]
    assert not (tmp_path / "evil.py").exists()
    assert len(res.skipped) == 3


def test_symlinks_are_not_extracted(tmp_path, cfg):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        info = zipfile.ZipInfo("link.py")
        info.external_attr = (stat.S_IFLNK | 0o777) << 16
        z.writestr(info, "/etc/passwd")
        z.writestr("real.py", "x = 1\n")
    res = extract_zip(write(tmp_path, buf.getvalue()), tmp_path / "out", cfg)
    assert res.files == ["real.py"]
    assert any("symbolic link" in s["reason"] for s in res.skipped)


def test_invalid_archive(tmp_path, cfg):
    with pytest.raises(IngestError, match="not a valid ZIP"):
        extract_zip(write(tmp_path, b"this is not a zip"), tmp_path / "out", cfg)


def test_zip_bomb_ratio_rejected(tmp_path, cfg):
    z = make_zip({"bomb.py": b"0" * (5 * 1024 * 1024)})
    with pytest.raises(IngestError, match="compression ratio"):
        extract_zip(write(tmp_path, z), tmp_path / "out", cfg)


def test_entry_and_size_limits(tmp_path, cfg):
    small = dataclasses.replace(cfg, max_archive_entries=3)
    with pytest.raises(IngestError, match="entries"):
        extract_zip(write(tmp_path, make_zip({f"f{i}.py": "x" for i in range(5)})), tmp_path / "o1", small)
    tiny = dataclasses.replace(cfg, max_uncompressed_bytes=100)
    with pytest.raises(IngestError, match="expands"):
        extract_zip(write(tmp_path, make_zip({"a.py": "x" * 500})), tmp_path / "o2", tiny)


def test_dependency_dirs_excluded_and_prefix_stripped(tmp_path, cfg):
    z = make_zip({"src/a.py": "x=1", "node_modules/lib/index.js": "x", ".git/HEAD": "ref"}, prefix="proj/")
    res = extract_zip(write(tmp_path, z), tmp_path / "out", cfg)
    assert res.files == ["src/a.py"]
    assert res.strip_prefix == "proj/"
    assert res.excluded_dirs == {"node_modules": 1, ".git": 1}
    assert "node_modules/lib/index.js" in res.entry_map  # still carried over to the output ZIP


@pytest.mark.parametrize("name,ok", [
    ("a/b.py", True), ("../x", False), ("a/../../x", False), ("/etc/x", False), ("c:x", False),
    ("a/b\x00.py", False), ("a/con. ", False), ("./a.py", True),
])
def test_sanitize(name, ok):
    assert (sanitize_relpath(name) is not None) == ok
