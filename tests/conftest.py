import dataclasses
import io
import sys
import time
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from cleanup_agent.config import load_settings  # noqa: E402

SAMPLE = ROOT / "samples" / "messy_shop"


@pytest.fixture
def cfg(tmp_path):
    return dataclasses.replace(load_settings(), data_dir=tmp_path / "data", allow_test_execution=False)


def make_zip(files: dict[str, bytes | str], prefix: str = "") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in files.items():
            z.writestr(prefix + name, data)
    return buf.getvalue()


def sample_zip() -> bytes:
    files = {}
    for p in SAMPLE.rglob("*"):
        if p.is_file() and "__pycache__" not in p.parts:
            files[p.relative_to(SAMPLE).as_posix()] = p.read_bytes()
    return make_zip(files, prefix="messy_shop/")


def wait_for(fn, timeout=60):
    end = time.time() + timeout
    while time.time() < end:
        if fn():
            return
        time.sleep(0.1)
    raise AssertionError("timed out waiting for background job")
