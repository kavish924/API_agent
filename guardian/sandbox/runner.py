"""Runs inside the sandbox container (spec 06). Standard library only.

    runner.py install [--pin REQ ...]   build /venv from the repo at /src (phase 1)
    runner.py check FILE ...            compile, lint, type-check, test (phase 2)
    runner.py probe URL ...             canary: report network reach, env and files

Each command prints one JSON object on the last line of stdout.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tomllib
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

SRC = Path("/src")
WORK = Path("/w/repo")
VENV = Path("/venv")
TOOLS = Path("/opt/tools/bin")
TEST_TIMEOUT = int(os.environ.get("TEST_TIMEOUT", "240"))
RUFF_RULES = "E9,F63,F7,F82"
REQUIREMENT_FILES = (
    "requirements.txt",
    "requirements-dev.txt",
    "requirements-test.txt",
    "requirements_dev.txt",
    "dev-requirements.txt",
    "test-requirements.txt",
)


def _run(cmd: list[str], *, cwd: Path | None = None, timeout: int = 600) -> tuple[int, str]:
    try:
        done = subprocess.run(
            cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout, check=False
        )
    except subprocess.TimeoutExpired:
        return 124, f"timed out after {timeout}s"
    return done.returncode, (done.stdout + done.stderr)[-4000:]


def _copy_src() -> None:
    if WORK.exists():
        shutil.rmtree(WORK)
    shutil.copytree(SRC, WORK, ignore=shutil.ignore_patterns(".git", ".venv", "__pycache__"))


def install(pins: list[str]) -> dict[str, object]:
    _copy_src()
    log: list[str] = []
    code, out = _run([sys.executable, "-m", "venv", str(VENV)])
    if code:
        return {"ok": False, "step": "venv", "log": out}
    pip = [str(VENV / "bin/python"), "-m", "pip", "install", "--disable-pip-version-check", "-q"]
    steps: list[list[str]] = [[*pip, "pytest"]]
    for name in REQUIREMENT_FILES:
        if (WORK / name).is_file():
            steps.append([*pip, "-r", str(WORK / name)])
    if _installable():
        # Editable, so the check phase (which recreates /w/repo from the tree under
        # test) imports the patched sources, not a copy of base built into the venv.
        # Extras that do not exist only warn; a project that does not build fails.
        steps.append([*pip, "-e", f"{WORK}[test,tests,dev]"])
    if pins:
        steps.append([*pip, *pins])
    for step in steps:
        code, out = _run(step, cwd=WORK)
        log.append(f"$ {' '.join(step[3:])}\n{out}")
        if code:
            return {"ok": False, "step": " ".join(step[3:]), "log": "\n".join(log)[-4000:]}
    code, freeze = _run([str(VENV / "bin/python"), "-m", "pip", "freeze"])
    return {"ok": True, "freeze": freeze.splitlines(), "log": "\n".join(log)[-2000:]}


def _installable() -> bool:
    """A project pip can build: setup.py, or a pyproject.toml that declares one.

    A pyproject.toml holding only `[tool.*]` config (common in application repos)
    is not a package, and installing it fails setuptools' layout discovery.
    """
    if (WORK / "setup.py").is_file():
        return True
    pyproject = WORK / "pyproject.toml"
    if not pyproject.is_file():
        return False
    try:
        data = tomllib.loads(pyproject.read_text("utf-8", "replace"))
    except tomllib.TOMLDecodeError:
        return True  # let pip report the broken file
    return "project" in data or "build-system" in data


def _ruff_configured() -> bool:
    if (WORK / "ruff.toml").is_file() or (WORK / ".ruff.toml").is_file():
        return True
    pyproject = WORK / "pyproject.toml"
    return pyproject.is_file() and "[tool.ruff" in pyproject.read_text("utf-8", "replace")


def _compile(files: list[str]) -> list[str]:
    errors: list[str] = []
    for name in files:
        try:
            compile((WORK / name).read_bytes(), name, "exec", dont_inherit=True)
        except SyntaxError as exc:
            errors.append(f"{name}:{exc.lineno}: {exc.msg}")
        except (ValueError, OSError) as exc:
            errors.append(f"{name}: {exc}")
    return errors


def _lint(files: list[str]) -> tuple[list[list[str]], str | None]:
    cmd = [str(TOOLS / "ruff"), "check", "--no-cache", "--output-format", "json"]
    if not _ruff_configured():
        cmd += ["--isolated", "--select", RUFF_RULES]
    done = subprocess.run(
        [*cmd, "--exit-zero", *files],
        cwd=WORK,
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    # With --exit-zero any non-zero exit is ruff itself failing (bad config, crash).
    if done.returncode:
        return [], f"ruff exited {done.returncode}: {done.stderr.strip()[-500:]}"
    try:
        items = json.loads(done.stdout or "[]")
    except json.JSONDecodeError:
        return [], f"ruff printed no JSON: {done.stdout.strip()[-300:]}"
    out: list[list[str]] = []
    for item in items:
        name = os.path.relpath(item["filename"], WORK).replace(os.sep, "/")
        out.append([name, str(item.get("code")), str(item.get("message"))])
    return out, None


def _types(files: list[str]) -> tuple[list[list[object]], str | None]:
    cmd = [
        str(TOOLS / "mypy"),
        "--python-executable",
        str(VENV / "bin/python"),
        "--ignore-missing-imports",
        "--follow-imports=silent",
        "--no-error-summary",
        "--show-error-codes",
        "--cache-dir=/tmp/mypy",
        "--output=json",
        *files,
    ]
    done = subprocess.run(cmd, cwd=WORK, capture_output=True, text=True, check=False, timeout=240)
    # 0 = clean, 1 = type errors; anything else (2: bad config, a plugin that cannot
    # be imported, an internal error) means mypy did not check the files.
    if done.returncode not in (0, 1):
        return [], f"mypy exited {done.returncode}: {(done.stderr or done.stdout).strip()[-500:]}"
    out: list[list[object]] = []
    for line in done.stdout.splitlines():
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue
        if item.get("severity") == "error":
            out.append(
                [
                    item["file"].replace(os.sep, "/"),
                    item["line"],
                    item.get("code") or "",
                    item["message"],
                ]
            )
    return out, None


def _tests() -> dict[str, object]:
    report = Path("/tmp/junit.xml")
    code, out = _run(
        [
            str(VENV / "bin/python"),
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:cacheprovider",
            f"--junitxml={report}",
        ],
        cwd=WORK,
        timeout=TEST_TIMEOUT,
    )
    if code == 124:
        return {"status": "timeout", "passed": [], "failed": [], "log": out}
    if code == 5:
        return {"status": "none", "passed": [], "failed": [], "log": out}
    if not report.is_file():
        return {"status": "error", "passed": [], "failed": [], "log": out}
    passed: list[str] = []
    failed: list[str] = []
    for case in ET.parse(report).getroot().iter("testcase"):  # noqa: S314 - our own file
        name = f"{case.get('classname')}::{case.get('name')}"
        if case.find("skipped") is not None:
            continue
        bad = case.find("failure") is not None or case.find("error") is not None
        (failed if bad else passed).append(name)
    return {"status": "ok", "passed": passed, "failed": failed, "log": out[-1500:]}


def check(files: list[str]) -> dict[str, object]:
    _copy_src()
    present = [f for f in files if (WORK / f).is_file()]
    lint, lint_error = _lint(present) if present else ([], None)
    types, types_error = _types(present) if present else ([], None)
    return {
        "compile": _compile(present),
        "lint": lint,
        "lint_error": lint_error,
        "types": types,
        "types_error": types_error,
        "tests": _tests(),
    }


def probe(urls: list[str]) -> dict[str, object]:
    reach: dict[str, str] = {}
    for url in urls:
        try:
            with urllib.request.urlopen(url, timeout=5) as response:  # noqa: S310
                reach[url] = f"ok {response.status}"
        except Exception as exc:  # noqa: BLE001 - any failure is the answer
            reach[url] = f"failed: {type(exc).__name__}"
    credentials = [
        str(p)
        for p in (Path.home() / ".config/gcloud", Path.home() / ".aws", Path.home() / ".ssh")
        if p.exists()
    ]
    return {
        "reach": reach,
        "env": sorted(os.environ),
        "credential_files": credentials,
        "uid": getattr(os, "getuid", lambda: -1)(),
    }


def main(argv: list[str]) -> int:
    command, rest = argv[0], argv[1:]
    if command == "install":
        pins = [rest[i + 1] for i, a in enumerate(rest) if a == "--pin"]
        result = install(pins)
    elif command == "check":
        result = check(rest)
    elif command == "probe":
        result = probe(rest)
    else:
        print(f"unknown command {command}", file=sys.stderr)
        return 2
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
