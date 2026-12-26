"""Two-phase Docker sandbox (spec 06), run on the local Docker engine.

Phase 1, **install**: a container on an internal network whose only way out is an
allow-listing proxy to PyPI builds a venv (a named volume) from the repo. Phase 2,
**check**: a container with no network compiles, lints, type-checks and tests the
repo against that venv. Containers run as a non-root user with every capability
dropped, a read-only root filesystem, CPU, memory, process and wall-clock limits,
and no environment from the host.

`SandboxRun` builds and checks `base` once, then verifies any number of patches
against it, so retries and eval fixers share one baseline (spec 06 notes).
"""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import uuid
from abc import ABC, abstractmethod
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from guardian.verify.static import L0, L1, L2, L3, Verification, after_lines

CONTEXT = Path(__file__).parent
# Tagged by content, so a changed runner or Dockerfile always gets a fresh image.
IMAGE = (
    "guardian-sandbox:"
    + hashlib.sha256(
        b"".join((CONTEXT / n).read_bytes() for n in ("Dockerfile", "runner.py", "proxy.py"))
    ).hexdigest()[:12]
)
NETWORK = "guardian-sbx"
PROXY = "guardian-sbx-proxy"
DEPENDENCY_FILES = ("requirements", "pyproject.toml", "setup.py", "setup.cfg", "Pipfile")


class SandboxError(Exception):
    """The sandbox itself failed (Docker missing, image build failed)."""


@dataclass(frozen=True)
class Limits:
    cpus: str = "2"
    memory: str = "2g"
    pids: int = 512
    install_seconds: int = 900
    check_seconds: int = 420
    test_seconds: int = 240


@dataclass
class Checked:
    compile: list[str]
    lint: list[tuple[str, str, str]]
    types: list[tuple[str, int, str, str]]
    tests: dict[str, Any]
    # Set when ruff or mypy itself failed (exit 2, bad config): that check did not run.
    lint_error: str | None = None
    types_error: str | None = None


def _docker(*args: str, timeout: int = 120, check: bool = True) -> subprocess.CompletedProcess[str]:
    try:
        done = subprocess.run(  # noqa: S603 - fixed argv, no shell
            ["docker", *args], capture_output=True, text=True, timeout=timeout, check=False
        )
    except FileNotFoundError as exc:
        raise SandboxError("docker is not installed") from exc
    if check and done.returncode:
        raise SandboxError(f"docker {args[0]} failed: {done.stderr.strip()[-400:]}")
    return done


def parse_result(stdout: str, stderr: str) -> dict[str, Any]:
    """runner.py's JSON object (its last line of stdout), or an `error` entry."""
    lines = stdout.strip().splitlines()
    try:
        result = json.loads(lines[-1]) if lines else {}
    except json.JSONDecodeError:
        result = {}
    if not isinstance(result, dict) or not result:
        return {"error": (stderr or stdout).strip()[-1000:]}
    return result


def parse_check(out: dict[str, Any]) -> Checked | dict[str, Any]:
    if "tests" not in out:
        return out
    return Checked(
        compile=list(out["compile"]),
        lint=[(a, b, c) for a, b, c in out["lint"]],
        types=[(a, int(b), c, d) for a, b, c, d in out["types"]],
        tests=dict(out["tests"]),
        lint_error=out.get("lint_error"),
        types_error=out.get("types_error"),
    )


class Sandbox(ABC):
    """Where the two phases run. A `volume` names one environment and its venv."""

    method = "sandbox"

    def __init__(self, work_dir: Path, limits: Limits | None = None) -> None:
        self.work_dir = work_dir
        self.limits = limits or Limits()
        self._envs: dict[str, tuple[str, dict[str, Any]]] = {}

    @abstractmethod
    def ensure_ready(self) -> None: ...

    @abstractmethod
    def install(self, src: Path, volume: str, pins: Sequence[str] = ()) -> dict[str, Any]:
        """Phase 1: build `volume` (a venv) from the repo at `src`, PyPI only."""

    @abstractmethod
    def check(self, src: Path, volume: str, files: Sequence[str]) -> Checked | dict[str, Any]:
        """Phase 2: run the checks with no network. A dict means it did not finish."""

    @abstractmethod
    def remove_volume(self, volume: str) -> None: ...

    def shared_environment(
        self, src: Path, pins: Sequence[str], cache_key: str
    ) -> tuple[str, dict[str, Any]]:
        """A venv built once per `cache_key` and reused (see `environment_key`).

        Only a successful install is kept: a failed or timed-out one (often a transient
        PyPI or proxy error) is removed, so the next caller tries again.
        """
        if cache_key in self._envs:
            return self._envs[cache_key]
        volume = f"gsbx-env-{cache_key}"
        installed = self.install(src, volume, pins)
        if installed.get("ok"):
            self._envs[cache_key] = (volume, installed)
        else:
            self.remove_volume(volume)
        return volume, installed

    def close(self) -> None:
        for volume, _ in self._envs.values():
            self.remove_volume(volume)
        self._envs.clear()


class DockerSandbox(Sandbox):
    method = "Docker sandbox"

    # --- setup ------------------------------------------------------------------------

    def ensure_ready(self, *, rebuild: bool = False) -> None:
        if rebuild or _docker("image", "inspect", IMAGE, check=False).returncode:
            _docker("build", "-q", "-t", IMAGE, str(CONTEXT), timeout=900)
        if _docker("network", "inspect", NETWORK, check=False).returncode:
            _docker("network", "create", "--internal", NETWORK)
        state = _docker("inspect", "-f", "{{.State.Running}} {{.Config.Image}}", PROXY, check=False)
        if state.stdout.strip() != f"true {IMAGE}":
            _docker("rm", "-f", PROXY, check=False)
            _docker(
                "run", "-d", "--name", PROXY, "--network", "bridge",
                "--user", "10001", "--cap-drop", "ALL", "--read-only",
                "--security-opt", "no-new-privileges", "--memory", "256m",
                IMAGE, "python", "/opt/guardian/proxy.py",
            )  # fmt: skip
            _docker("network", "connect", NETWORK, PROXY)

    # --- containers -------------------------------------------------------------------

    def _base_flags(self, name: str) -> list[str]:
        lim = self.limits
        return [
            "run", "--rm", "--name", name, "--user", "10001",
            "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--read-only",
            "--pids-limit", str(lim.pids), "--cpus", lim.cpus, "--memory", lim.memory,
            "--tmpfs", "/tmp:rw,exec,size=1g,uid=10001,gid=10001",
            "--tmpfs", "/w:rw,exec,size=2g,uid=10001,gid=10001",
            "-e", "HOME=/tmp", "-e", f"TEST_TIMEOUT={lim.test_seconds}",
        ]  # fmt: skip

    def _run(self, flags: list[str], command: list[str], timeout: int) -> dict[str, Any]:
        name = flags[flags.index("--name") + 1]
        try:
            done = _docker(*flags, IMAGE, "python", "/opt/guardian/runner.py", *command,
                           timeout=timeout, check=False)  # fmt: skip
        except subprocess.TimeoutExpired:
            _docker("rm", "-f", name, check=False)
            return {"timeout": True}
        return parse_result(done.stdout, done.stderr)

    def install(self, src: Path, volume: str, pins: Sequence[str] = ()) -> dict[str, Any]:
        """Phase 1: build `volume` (a venv) from the repo at `src`, PyPI only."""
        _docker("volume", "create", volume)
        flags = self._base_flags(f"{volume}-install")
        flags += [
            "--network", NETWORK,
            "-e", f"HTTPS_PROXY=http://{PROXY}:3128", "-e", f"HTTP_PROXY=http://{PROXY}:3128",
            "--mount", f"type=bind,source={src.resolve()},target=/src,readonly",
            "--mount", f"type=volume,source={volume},target=/venv",
        ]  # fmt: skip
        args = ["install"]
        for pin in pins:
            args += ["--pin", pin]
        return self._run(flags, args, self.limits.install_seconds)

    def check(self, src: Path, volume: str, files: Sequence[str]) -> Checked | dict[str, Any]:
        """Phase 2: run the checks with no network. A dict means it did not finish."""
        flags = self._base_flags(f"{volume}-check-{uuid.uuid4().hex[:6]}")
        flags += [
            "--network", "none",
            "--mount", f"type=bind,source={src.resolve()},target=/src,readonly",
            "--mount", f"type=volume,source={volume},target=/venv,readonly",
        ]  # fmt: skip
        return parse_check(self._run(flags, ["check", *files], self.limits.check_seconds))

    def probe(self, phase: str, urls: Sequence[str]) -> dict[str, Any]:
        """Security canary: what a container in `phase` can reach and see (F6.11)."""
        flags = self._base_flags(f"guardian-probe-{uuid.uuid4().hex[:6]}")
        if phase == "install":
            flags += ["--network", NETWORK, "-e", f"HTTPS_PROXY=http://{PROXY}:3128",
                      "-e", f"HTTP_PROXY=http://{PROXY}:3128"]  # fmt: skip
        else:
            flags += ["--network", "none"]
        return self._run(flags, ["probe", *urls], 60)

    def remove_volume(self, volume: str) -> None:
        _docker("volume", "rm", "-f", volume, check=False)


def _tree(dest: Path, repo: Path, files: Mapping[str, str]) -> Path:
    if dest.exists():
        shutil.rmtree(dest)
    shutil.copytree(repo, dest, ignore=shutil.ignore_patterns(".git", ".venv", "__pycache__"))
    for path, text in files.items():
        target = dest / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(text.encode("utf-8"))
    return dest


def _changes_dependencies(paths: Sequence[str]) -> bool:
    return any(Path(p).name.startswith(DEPENDENCY_FILES) for p in paths)


def _without_lines(items: Sequence[tuple[str, int, str, str]]) -> list[tuple[str, str, str]]:
    return [(f, code, msg) for f, _, code, msg in items]


def _new_keys(before: Sequence[Any], after: Sequence[Any]) -> list[Any]:
    left: dict[Any, int] = {}
    for key in before:
        left[key] = left.get(key, 0) + 1
    out = []
    for key in after:
        if left.get(key, 0):
            left[key] -= 1
        else:
            out.append(key)
    return out


PROJECT_FILES = ("pyproject.toml", "setup.py", "setup.cfg")


def environment_key(src: Path, pins: Sequence[str]) -> str | None:
    """A cache key for the venv built from `src`, or None when it must not be shared.

    A repo installed only from requirement files gets the same venv as any other repo
    with the same requirement files and pins; a project that is itself installed does
    not, since its own code is built into the venv.
    """
    if any((src / name).is_file() for name in PROJECT_FILES):
        return None
    digest = hashlib.sha256()
    for path in sorted(src.glob("*requirements*.txt")):
        digest.update(path.name.encode() + b"\0" + path.read_bytes() + b"\0")
    digest.update("\0".join(pins).encode())
    return digest.hexdigest()[:16]


@dataclass
class SandboxRun:
    """One repo at one base commit: `base` is built and checked once (spec 06)."""

    sandbox: Sandbox
    repo: Path
    base_pins: Sequence[str] = ()
    key: str = field(default_factory=lambda: uuid.uuid4().hex[:10])
    _base_env: tuple[str, dict[str, Any]] | None = None
    _volumes: list[str] = field(default_factory=list)
    _base_checks: dict[tuple[str, ...], Checked] = field(default_factory=dict)

    def _environment(self, src: Path, pins: Sequence[str]) -> tuple[str, dict[str, Any]]:
        cache_key = environment_key(src, pins)
        if cache_key is not None:
            return self.sandbox.shared_environment(src, pins, cache_key)
        volume = f"gsbx-{self.key}-{uuid.uuid4().hex[:6]}"
        self._volumes.append(volume)
        return volume, self.sandbox.install(src, volume, pins)

    def _base(self) -> tuple[str, dict[str, Any]]:
        if self._base_env is not None:
            return self._base_env
        env = self._environment(self.repo, self.base_pins)
        if env[1].get("ok"):  # a failure is retried by the next verify
            self._base_env = env
        return env

    def _base_check(self, volume: str, files: Sequence[str]) -> Checked | dict[str, Any]:
        key = tuple(sorted(files))
        if key in self._base_checks:
            return self._base_checks[key]
        checked = self.sandbox.check(self.repo, volume, key)
        if isinstance(checked, Checked):  # a check that did not finish is retried
            self._base_checks[key] = checked
        return checked

    def verify(
        self,
        changed: Mapping[str, tuple[str, str]],
        *,
        fixed_pins: Sequence[str] = (),
        report_only_lines: Mapping[str, Sequence[int]] | None = None,
    ) -> Verification:
        """Verify a patch (`path -> (before, after)`) to L0-L3 against `base`."""
        result = Verification(level=L0, notes=[], method=self.sandbox.method)
        base_volume, base_install = self._base()
        if not base_install.get("ok"):
            result.notes.append("could-not-install: base " + str(base_install.get("step", "")))
            result.install_log = str(base_install.get("log") or base_install.get("error", ""))
            return result
        python = sorted(p for p in changed if p.endswith(".py"))
        fixed_dir = _tree(
            self.sandbox.work_dir / f"{self.key}-{uuid.uuid4().hex[:6]}",
            self.repo,
            {path: texts[1] for path, texts in changed.items()},
        )
        try:
            volume = base_volume
            if fixed_pins or _changes_dependencies(list(changed)):
                volume, installed = self._environment(fixed_dir, fixed_pins)
                if not installed.get("ok"):
                    result.notes.append(
                        "could-not-install: fixed " + str(installed.get("step", ""))
                    )
                    result.install_log = str(installed.get("log") or installed.get("error", ""))
                    return result
            else:
                result.notes.append("base and fixed share one environment (no bump)")
            base = self._base_check(base_volume, python)
            fixed = self.sandbox.check(fixed_dir, volume, python)
        finally:
            shutil.rmtree(fixed_dir, ignore_errors=True)
        if not isinstance(base, Checked) or not isinstance(fixed, Checked):
            bad = base if not isinstance(base, Checked) else fixed
            result.notes.append(f"sandbox check did not finish: {json.dumps(bad)[:300]}")
            return result
        return _compare(result, base, fixed, changed, report_only_lines or {})

    def close(self) -> None:
        """Remove this run's own volumes; shared environments stay with the sandbox."""
        for volume in self._volumes:
            self.sandbox.remove_volume(volume)
        self._volumes.clear()


def _compare(
    result: Verification,
    base: Checked,
    fixed: Checked,
    changed: Mapping[str, tuple[str, str]],
    report_only: Mapping[str, Sequence[int]],
) -> Verification:
    result.compile_errors = fixed.compile
    if result.compile_errors:
        return result
    # A checker that did not run proves nothing: stop below the level it gates.
    lint_error = fixed.lint_error or base.lint_error
    if lint_error:
        result.notes.append(f"lint could not run: {lint_error}")
        return result
    result.lint_errors = [f"{f}: {c} {m}" for f, c, m in _new_keys(base.lint, fixed.lint)]
    if result.lint_errors:
        return result
    result.level = L1
    types_error = fixed.types_error or base.types_error
    if types_error:
        result.notes.append(f"type check could not run: {types_error}")
        return result

    left: dict[str, set[int]] = {}
    for path, lines in report_only.items():
        texts = changed.get(path)
        left[path] = after_lines(texts[0], texts[1], lines) if texts else set(lines)
    new = set(_new_keys(_without_lines(base.types), _without_lines(fixed.types)))
    for f, line, code, msg in fixed.types:
        if (f, code, msg) not in new:
            continue
        text = f"{f}:{line}: {msg} [{code}]"
        (result.remaining if line in left.get(f, set()) else result.type_errors).append(text)
    if result.type_errors:
        return result
    result.level = L2

    base_tests, fixed_tests = base.tests, fixed.tests
    result.could_not_run = list(base_tests.get("failed", []))
    if base_tests.get("status") == "none":
        result.notes.append("tests: none")
        return result
    passed = list(base_tests.get("passed", []))
    if base_tests.get("status") != "ok" or not passed:
        result.notes.append(f"tests could not run in base ({base_tests.get('status')})")
        return result
    if fixed_tests.get("status") != "ok":
        result.failed_tests = passed
        result.notes.append(f"tests did not finish in fixed ({fixed_tests.get('status')})")
        result.test_log = str(fixed_tests.get("log", ""))
        return result
    fixed_passed = set(fixed_tests.get("passed", []))
    result.failed_tests = [t for t in passed if t not in fixed_passed]
    if result.failed_tests:
        result.test_log = str(fixed_tests.get("log", ""))
        return result
    result.level = L3
    result.notes.append(f"tests: {len(passed)} passed in base and fixed")
    return result


__all__ = ["L0", "L1", "L2", "L3", "DockerSandbox", "Sandbox", "SandboxError", "SandboxRun"]
