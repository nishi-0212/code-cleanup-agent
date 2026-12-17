"""Detect and (only when explicitly allowed) run a project's tests before/after refactoring.

Running tests EXECUTES uploaded code. It is therefore disabled unless the
operator sets CLEANUP_ALLOW_TEST_EXECUTION=1, and even then each run is
started explicitly by the user. Runs happen in a throwaway copy of the
project, with a scrubbed environment (no API keys or other secrets),
a time limit, and the whole process tree is killed on timeout. This is
isolation, not a sandbox: run the agent itself in a container/VM if you
analyze code you don't trust.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

NODE = shutil.which("node")


def detect_tests(root: Path, files: list[str]) -> list[dict]:
    suites = []
    py_tests = [f for f in files if f.endswith(".py") and (
        re.search(r"(^|/)tests?/", f) or Path(f).name.startswith("test_") or Path(f).name.endswith("_test.py"))]
    if py_tests:
        suites.append({"id": "pytest", "language": "python", "runner": "pytest", "cwd": ".",
                       "runnable": True, "files": len(py_tests), "note": None})

    js_tests = [f for f in files if re.search(r"\.(test|spec)\.(m|c)?[jt]sx?$", f) or re.search(r"(^|/)(__tests__|test)/.*\.(m|c)?js$", f)]
    pkg_dirs = {}
    for f in files:
        if Path(f).name == "package.json":
            try:
                pkg = json.loads((root / f).read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            script = (pkg.get("scripts") or {}).get("test")
            if script:
                pkg_dirs[str(Path(f).parent.as_posix())] = script
    if js_tests or pkg_dirs:
        for d, script in (pkg_dirs or {".": None}).items():
            native = script is None or re.fullmatch(r"\s*node\s+--test\b[^&|;]*", script or "") is not None
            ts_only = all(re.search(r"\.tsx?$", t) for t in js_tests) and js_tests
            runnable = bool(NODE) and native and not ts_only
            note = None
            if not NODE:
                note = "Node.js is not installed."
            elif not native:
                note = f"Test script '{script}' needs third-party tools/dependencies (not installed; node_modules is never extracted)."
            elif ts_only:
                note = "TypeScript tests need a compiler/loader that is not available."
            suites.append({"id": f"node:{d}", "language": "javascript", "runner": "node --test", "cwd": d,
                           "runnable": runnable, "files": len(js_tests), "note": note})
    if any(f.startswith("src/test/") or f.endswith("Test.java") for f in files if f.endswith(".java")):
        suites.append({"id": "java", "language": "java", "runner": "maven/gradle", "cwd": ".", "runnable": False,
                       "files": sum(1 for f in files if f.endswith("Test.java")),
                       "note": "Java test execution is not supported by this tool."})
    if any(Path(f).name in ("phpunit.xml", "phpunit.xml.dist") or f.endswith("Test.php") for f in files):
        suites.append({"id": "phpunit", "language": "php", "runner": "phpunit", "cwd": ".", "runnable": False,
                       "files": sum(1 for f in files if f.endswith("Test.php")),
                       "note": "PHP test execution is not supported by this tool."})
    return suites


def _scrubbed_env(workdir: Path) -> dict:
    home = workdir / ".cleanup_home"
    tmp = workdir / ".cleanup_tmp"
    home.mkdir(exist_ok=True)
    tmp.mkdir(exist_ok=True)
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(home), "USERPROFILE": str(home),
        "TEMP": str(tmp), "TMP": str(tmp), "TMPDIR": str(tmp),
        "PYTHONDONTWRITEBYTECODE": "1", "PYTHONHASHSEED": "0", "NO_COLOR": "1", "CI": "1",
    }
    for key in ("SYSTEMROOT", "SYSTEMDRIVE", "COMSPEC", "PATHEXT", "LANG"):
        if key in os.environ:
            env[key] = os.environ[key]
    return env


def _kill_tree(proc: subprocess.Popen) -> None:
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True, timeout=30)
        else:
            os.killpg(proc.pid, signal.SIGKILL)
    except Exception:
        proc.kill()


def _run(cmd: list[str], cwd: Path, env: dict, timeout: int) -> tuple[int | None, str, bool]:
    kwargs = {}
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
    proc = subprocess.Popen(cmd, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            stdin=subprocess.DEVNULL, text=True, encoding="utf-8", errors="replace", **kwargs)
    try:
        out, _ = proc.communicate(timeout=timeout)
        return proc.returncode, out[-20000:], False
    except subprocess.TimeoutExpired:
        _kill_tree(proc)
        try:
            out, _ = proc.communicate(timeout=10)
        except Exception:
            out = ""
        return None, (out or "")[-20000:], True


def parse_junit(path: Path) -> dict[str, str]:
    if not path.exists() or path.stat().st_size > 10 * 1024 * 1024:
        return {}
    try:
        tree = ET.parse(path)
    except ET.ParseError:
        return {}
    results = {}
    for case in tree.iter("testcase"):
        cid = f"{case.get('classname') or case.get('file') or ''}::{case.get('name')}"
        status = "passed"
        for child in case:
            if child.tag in ("failure",):
                status = "failed"
            elif child.tag == "error":
                status = "error"
            elif child.tag == "skipped":
                status = "skipped"
        results[cid] = status
    return results


def run_suite(suite: dict, workdir: Path, label: str, timeout: int) -> dict:
    env = _scrubbed_env(workdir)
    out_file = workdir / f".cleanup_junit_{label}_{re.sub(r'[^A-Za-z0-9]', '_', suite['id'])}.xml"
    cwd = (workdir / suite["cwd"]).resolve()
    if suite["runner"] == "pytest":
        cmd = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-o", "junit_family=xunit2",
               f"--junitxml={out_file}"]
    else:
        cmd = [NODE, "--test", "--test-reporter=junit", f"--test-reporter-destination={out_file}"]
    code, output, timed_out = _run(cmd, cwd, env, timeout)
    tests = parse_junit(out_file)
    counts = {s: sum(1 for v in tests.values() if v == s) for s in ("passed", "failed", "error", "skipped")}
    return {"suite": suite["id"], "exit_code": code, "timed_out": timed_out, "tests": tests,
            "counts": counts, "output": output}


def prepare_workdir(original_root: Path, workdir: Path, modified: dict[str, bytes]) -> None:
    if workdir.exists():
        shutil.rmtree(workdir, ignore_errors=True)
    shutil.copytree(original_root, workdir)
    for rel, data in modified.items():
        target = workdir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)


def compare(before: dict, after: dict) -> dict:
    b, a = before.get("tests", {}), after.get("tests", {})
    regressions = sorted(t for t, s in b.items() if s == "passed" and a.get(t) != "passed")
    fixed = sorted(t for t, s in b.items() if s in ("failed", "error") and a.get(t) == "passed")
    missing = sorted(t for t in b if t not in a)
    new = sorted(t for t in a if t not in b)
    if before.get("timed_out") or after.get("timed_out"):
        verdict = "inconclusive"
    elif not b and not a:
        verdict = "no_results"
    elif regressions:
        verdict = "regressions"
    else:
        verdict = "no_regressions"
    return {"verdict": verdict, "regressions": regressions, "fixed": fixed, "missing": missing, "new": new}
