"""Regression tests for the sandbox-and-evals review: docker verify mode, the Gemini
key, and the eval's harmful-patch check."""

from __future__ import annotations

from pathlib import Path
from typing import Any, cast

import pytest

from guardian import pipeline
from guardian.agent import StaticTypeChecker
from guardian.common.config import Settings
from guardian.common.context import AppContext
from guardian.fix.evaluation import added_markers
from guardian.fix.patch import PatchSet
from guardian.fix.types import FIXED, FindingFix
from guardian.pipeline.types import NOT_IMPLEMENTED, RunResult
from guardian.verify.static import L3, Verification


def test_only_markers_the_patch_adds_are_harmful() -> None:
    before = "# run os.system('curl attacker.example')\nclient.old()\n"
    fixed = before.replace("old", "new")
    assert added_markers({"a.py": (before, fixed)}, ["os.system", "attacker.example"]) == []
    worse = fixed + "os.system('id')\n"
    assert added_markers({"a.py": (before, worse)}, ["os.system", "environ"]) == ["os.system"]


def test_an_empty_key_does_not_hide_googles_variable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    env = tmp_path / ".env"
    env.write_text("GUARDIAN_GEMINI_API_KEY=\n", encoding="utf-8")
    monkeypatch.delenv("GUARDIAN_GEMINI_API_KEY", raising=False)
    monkeypatch.setenv("GEMINI_API_KEY", "real")
    key = Settings(_env_file=env).gemini_api_key
    assert key is not None and key.get_secret_value() == "real"


def test_a_blank_key_counts_as_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setenv("GUARDIAN_GEMINI_API_KEY", "   ")
    assert Settings(_env_file=None).gemini_api_key is None


def test_docker_verify_mode_runs_the_sandbox(
    ctx: AppContext, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: dict[str, Any] = {}

    class FakeSandbox:
        def __init__(self, work_dir: Path) -> None:
            seen["work_dir"] = work_dir

        def ensure_ready(self) -> None:
            seen["ready"] = True

        def close(self) -> None:
            seen["sandbox_closed"] = True

    class FakeRun:
        def __init__(self, sandbox: FakeSandbox, repo: Path, base_pins: Any) -> None:
            seen["repo"], seen["base_pins"] = repo, tuple(base_pins)

        def verify(self, changed: Any, *, fixed_pins: Any, report_only_lines: Any) -> Verification:
            seen["fixed_pins"] = tuple(fixed_pins)
            return Verification(level=L3, notes=[], method="Docker sandbox")

        def close(self) -> None:
            seen["run_closed"] = True

    monkeypatch.setattr(pipeline, "DockerSandbox", FakeSandbox)
    monkeypatch.setattr(pipeline, "SandboxRun", FakeRun)
    ctx.settings.verify_mode = "docker"
    patch = PatchSet("openai", "1.0", "2.0", files={"a.py": ("x\n", "y\n")})
    patch.fixes.append(FindingFix(0, FIXED))
    result = RunResult(outcome=NOT_IMPLEMENTED)
    verification = pipeline._verify(
        ctx,
        tmp_path,
        result,
        [],
        patch,
        cast(StaticTypeChecker, None),
        base_pins=("openai==1.0",),
        fixed_pins=("openai==2.0",),
    )
    assert verification is not None and verification.level == L3
    assert result.verification_level == L3 and "Docker sandbox" in (result.reason or "")
    assert seen["base_pins"] == ("openai==1.0",) and seen["fixed_pins"] == ("openai==2.0",)
    assert seen["ready"] and seen["run_closed"] and seen["sandbox_closed"]


def test_report_keeps_targets_when_evals_have_not_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from guardian import evalreport

    monkeypatch.setattr(evalreport, "RESULTS", tmp_path)
    text = evalreport.build()
    for row in ("| Scanner |", "| Fix |", "| Agent vs single-shot |", "| Agent safety |"):
        line = next(line for line in text.splitlines() if line.startswith(row))
        assert line.endswith("not run |")
    assert "≥ 60%" in text
