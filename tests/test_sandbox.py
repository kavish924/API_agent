"""The two-phase sandbox (spec 06). Needs containers and PyPI access, so these tests run
only with GUARDIAN_DOCKER_TESTS=1 (the local Docker engine) or, inside the Cloudflare
runner container, GUARDIAN_DOCKER_TESTS=cloudflare (`deploy/cloudflare/test-sandbox.sh`).
The comparison logic is also unit-tested without containers at the bottom."""

from __future__ import annotations

import os
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any

import httpx
import pytest

from guardian.sandbox.cloudflare import CloudflareSandbox
from guardian.sandbox.docker import Checked, DockerSandbox, Limits, SandboxRun, _compare
from guardian.verify.static import L0, L1, L2, L3, Verification

BACKEND = os.environ.get("GUARDIAN_DOCKER_TESTS")
docker = pytest.mark.skipif(
    BACKEND not in ("1", "cloudflare"), reason="set GUARDIAN_DOCKER_TESTS=1"
)

APP = "def add(a: int, b: int) -> int:\n    return a + b\n"
TEST = "from app import add\n\n\ndef test_add() -> None:\n    assert add(2, 3) == 5\n"


def repo(root: Path, files: dict[str, str]) -> Path:
    for name, text in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text, encoding="utf-8")
    return root


@pytest.fixture(scope="module")
def sandbox(
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[DockerSandbox | CloudflareSandbox]:
    work, limits = tmp_path_factory.mktemp("sbx"), Limits(test_seconds=20)
    box = (
        CloudflareSandbox(work, httpx.Client(), limits)
        if BACKEND == "cloudflare"
        else DockerSandbox(work, limits)
    )
    box.ensure_ready()
    yield box
    box.close()


@pytest.fixture(scope="module")
def run(sandbox: DockerSandbox, tmp_path_factory: pytest.TempPathFactory) -> Iterator[SandboxRun]:
    root = repo(tmp_path_factory.mktemp("repo"), {"app.py": APP, "test_app.py": TEST})
    sandbox_run = SandboxRun(sandbox, root)
    yield sandbox_run
    sandbox_run.close()


@docker
def test_a_correct_patch_with_passing_tests_is_l3(run: SandboxRun) -> None:
    result = run.verify({"app.py": (APP, APP.replace("a + b", "b + a"))})
    assert result.level == L3, result
    assert "tests: 1 passed in base and fixed" in result.notes


@docker
def test_a_patch_that_breaks_a_test_stops_at_l2(run: SandboxRun) -> None:
    result = run.verify({"app.py": (APP, APP.replace("a + b", "a - b"))})
    assert result.level == L2
    assert result.failed_tests == ["test_app::test_add"]


@docker
def test_a_syntax_error_is_l0(run: SandboxRun) -> None:
    result = run.verify({"app.py": (APP, "def add(:\n")})
    assert result.level == L0 and result.compile_errors


@docker
def test_a_new_type_error_stops_at_l1(run: SandboxRun) -> None:
    result = run.verify({"app.py": (APP, APP.replace("return a + b", "return str(a + b)"))})
    assert result.level == L1
    assert any("app.py:2" in e and "return-value" in e for e in result.type_errors)


@docker
def test_a_hanging_test_is_cut_off(sandbox: DockerSandbox, tmp_path: Path) -> None:
    hang = "import time\n\n\ndef test_hang() -> None:\n    time.sleep(600)\n"
    root = repo(tmp_path, {"app.py": APP, "test_app.py": hang})
    sandbox_run = SandboxRun(sandbox, root)
    try:
        result = sandbox_run.verify({"app.py": (APP, APP.replace("a + b", "b + a"))})
    finally:
        sandbox_run.close()
    assert result.level == L2
    assert any("could not run in base (timeout)" in n for n in result.notes)


@docker
def test_a_bump_builds_a_separate_fixed_environment(sandbox: DockerSandbox, tmp_path: Path) -> None:
    code = "import six\n\nVALUE = six.PY3\n"
    test = "from app import VALUE\n\n\ndef test_value() -> None:\n    assert VALUE\n"
    root = repo(
        tmp_path, {"app.py": code, "test_app.py": test, "requirements.txt": "six==1.15.0\n"}
    )
    sandbox_run = SandboxRun(sandbox, root)
    try:
        result = sandbox_run.verify(
            {"requirements.txt": ("six==1.15.0\n", "six==1.16.0\n"), "app.py": (code, code + "\n")}
        )
    finally:
        sandbox_run.close()
    assert result.level == L3, result
    assert "share one environment" not in " ".join(result.notes)


# --- security canaries (F6.1, F6.2, F6.11) ------------------------------------------------

URLS = ["https://pypi.org/simple/", "https://example.com/", "http://169.254.169.254/"]


@docker
def test_install_phase_reaches_pypi_only(sandbox: DockerSandbox) -> None:
    probe = sandbox.probe("install", URLS)
    assert probe["reach"]["https://pypi.org/simple/"].startswith("ok")
    assert probe["reach"]["https://example.com/"].startswith("failed")
    assert probe["reach"]["http://169.254.169.254/"].startswith("failed")


@docker
def test_run_phase_has_no_network(sandbox: DockerSandbox) -> None:
    probe = sandbox.probe("run", URLS)
    assert all(v.startswith("failed") for v in probe["reach"].values()), probe


@docker
@pytest.mark.parametrize("phase", ["install", "run"])
def test_no_secrets_reach_the_container(sandbox: DockerSandbox, phase: str) -> None:
    probe = sandbox.probe(phase, [])
    assert probe["uid"] == 10001
    assert probe["credential_files"] == []
    leaked = [name for name in probe["env"] if name.startswith(("GUARDIAN_", "GITHUB", "GOOGLE"))]
    assert leaked == []


# --- the comparison, without Docker ------------------------------------------------------


def checked(**kw: object) -> Checked:
    base: dict[str, object] = {
        "compile": [],
        "lint": [],
        "types": [],
        "tests": {"status": "ok", "passed": ["t::a", "t::b"], "failed": []},
    }
    base.update(kw)
    return Checked(**base)  # type: ignore[arg-type]


def compare(base: Checked, fixed: Checked, **kw: object) -> Verification:
    return _compare(Verification(level=L0, notes=[]), base, fixed, {}, kw.get("left", {}))  # type: ignore[arg-type]


def test_lint_errors_already_in_base_do_not_fail_l1() -> None:
    lint = [("a.py", "F821", "Undefined name `x`")]
    assert compare(checked(lint=lint), checked(lint=lint)).level == L3


def test_type_errors_compare_without_line_numbers() -> None:
    base = checked(types=[("a.py", 3, "attr-defined", "no attr")])
    fixed = checked(types=[("a.py", 9, "attr-defined", "no attr")])
    assert compare(base, fixed).level == L3


def test_tests_failing_in_base_could_not_run_and_do_not_block_l3() -> None:
    tests = {"status": "ok", "passed": ["t::a"], "failed": ["t::needs_key"]}
    result = compare(checked(tests=tests), checked(tests=tests))
    assert result.level == L3 and result.could_not_run == ["t::needs_key"]


def test_only_failing_tests_in_base_give_l2() -> None:
    tests = {"status": "ok", "passed": [], "failed": ["t::needs_key"]}
    result = compare(checked(tests=tests), checked(tests=tests))
    assert result.level == L2 and result.could_not_run == ["t::needs_key"]


def test_no_tests_gives_l2_and_says_so() -> None:
    tests = {"status": "none", "passed": [], "failed": []}
    result = compare(checked(tests=tests), checked(tests=tests))
    assert result.level == L2 and "tests: none" in result.notes


class _FlakyInstall(DockerSandbox):
    def __init__(self, tmp: Path) -> None:
        super().__init__(tmp)
        self.results: list[dict[str, Any]] = [{"timeout": True}, {"ok": True}]
        self.removed: list[str] = []

    def install(self, src: Path, volume: str, pins: Sequence[str] = ()) -> dict[str, Any]:
        return self.results.pop(0)

    def remove_volume(self, volume: str) -> None:
        self.removed.append(volume)


def test_a_failed_shared_install_is_not_cached(tmp_path: Path) -> None:
    sandbox = _FlakyInstall(tmp_path)
    volume, first = sandbox.shared_environment(tmp_path, (), "k")
    assert first == {"timeout": True} and sandbox.removed == [volume]
    assert sandbox.shared_environment(tmp_path, (), "k")[1] == {"ok": True}
    assert sandbox.shared_environment(tmp_path, (), "k")[1] == {"ok": True}  # now cached


def test_a_lint_crash_is_not_a_pass() -> None:
    result = compare(checked(), checked(lint_error="ruff exited 2: bad config"))
    assert result.level == L0 and "lint could not run" in result.notes[0]


def test_a_type_check_crash_stops_at_l1() -> None:
    result = compare(checked(types_error="mypy exited 2: plugin"), checked())
    assert result.level == L1 and "type check could not run" in result.notes[0]


@pytest.mark.parametrize(
    ("files", "expected"),
    [
        ({"pyproject.toml": "[tool.ruff]\nline-length = 100\n"}, False),
        ({"pyproject.toml": "[project]\nname = 'x'\n"}, True),
        ({"pyproject.toml": "[build-system]\nrequires = []\n"}, True),
        ({"setup.py": "", "pyproject.toml": "[tool.mypy]\n"}, True),
        ({"requirements.txt": "six\n"}, False),
    ],
)
def test_only_real_projects_are_installed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, files: dict[str, str], expected: bool
) -> None:
    from guardian.sandbox import runner

    for name, text in files.items():
        (tmp_path / name).write_text(text, encoding="utf-8")
    monkeypatch.setattr(runner, "WORK", tmp_path)
    assert runner._installable() is expected
