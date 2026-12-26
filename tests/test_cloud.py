"""The Cloudflare runtime (spec 09): adapters, runner service and sandbox client, with a
fake gateway in place of the Worker."""

from __future__ import annotations

import contextlib
import io
import json
import tarfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from guardian import pipeline
from guardian.cloud.adapters import R2BlobStore, RemotePause, WorkflowQueue
from guardian.cloud.runner import JobRunner, create_runner_app
from guardian.common.config import Settings
from guardian.common.context import AppContext, build_context
from guardian.common.jobs import Job, JobType
from guardian.common.llm import StubProvider
from guardian.pipeline.types import POLL_OK, PollResult, RunResult
from guardian.sandbox.cloudflare import CloudflareSandbox, pack
from guardian.sandbox.docker import SandboxError, SandboxRun
from guardian.verify.static import L0, L3


def client(handler: Callable[[httpx.Request], httpx.Response]) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


# --- adapters -----------------------------------------------------------------------------


def test_r2_blobs_round_trip() -> None:
    stored: dict[str, bytes] = {}

    def gateway(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "blobs.internal"
        key = request.url.path[1:]
        if request.method == "PUT":
            stored[key] = request.read()
            return httpx.Response(200)
        if key not in stored:
            return httpx.Response(404)
        return httpx.Response(200, content=stored[key] if request.method == "GET" else b"")

    blobs = R2BlobStore(client(gateway))
    ref = blobs.put("patches/run 1.diff", b"\x00raw")
    assert blobs.get(ref) == b"\x00raw"
    assert blobs.exists(ref) and not blobs.exists("other")
    with pytest.raises(FileNotFoundError):
        blobs.get("other")
    with pytest.raises(ValueError, match="Invalid blob key"):
        blobs.put("../escape", b"")


def test_a_failed_blob_read_is_not_reported_as_missing() -> None:
    blobs = R2BlobStore(client(lambda _: httpx.Response(500)))
    with pytest.raises(httpx.HTTPStatusError):
        blobs.exists("a")


def test_the_queue_starts_a_workflow_per_job() -> None:
    seen: list[dict[str, Any]] = []

    def gateway(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "http://control.internal/jobs"
        seen.append(json.loads(request.read()))
        return httpx.Response(202)

    WorkflowQueue(client(gateway)).publish(Job(JobType.RUN, {"repo": "o/r"}, "id1"))
    assert seen == [{"id": "id1", "type": "run", "payload": {"repo": "o/r"}}]
    with pytest.raises(httpx.HTTPStatusError):
        WorkflowQueue(client(lambda _: httpx.Response(503))).publish(Job(JobType.POLL))


@pytest.mark.parametrize(
    ("response", "paused"),
    [
        (httpx.Response(200, json={"paused": False}), False),
        (httpx.Response(200, json={"paused": True}), True),
        (httpx.Response(200, json={}), True),
        (httpx.Response(200, text="<html>"), True),
        (httpx.Response(500), True),
    ],
)
def test_an_unreadable_pause_switch_means_paused(response: httpx.Response, paused: bool) -> None:
    assert RemotePause(client(lambda _: response))() is paused


def test_the_cloudflare_runtime_selects_the_adapters(migrated_url: str, tmp_path: Path) -> None:
    settings = Settings(
        database_url=migrated_url, runtime="cloudflare", work_dir=tmp_path, _env_file=None
    )
    http = client(lambda _: httpx.Response(200, json={"paused": True}))
    ctx = build_context(settings, provider=StubProvider([]), http=http)
    try:
        assert isinstance(ctx.blobs, R2BlobStore) and isinstance(ctx.queue, WorkflowQueue)
        assert ctx.is_paused()
    finally:
        ctx.engine.dispose()


@pytest.mark.parametrize("scheme", ["postgres", "postgresql"])
def test_hosted_postgres_urls_use_the_installed_driver(scheme: str) -> None:
    settings = Settings(database_url=f"{scheme}://u:p@h/db?sslmode=require", _env_file=None)
    assert settings.database_url == "postgresql+psycopg://u:p@h/db?sslmode=require"


# --- the runner service -------------------------------------------------------------------


def test_a_job_runs_once_and_reports_its_status() -> None:
    ran: list[str] = []
    pending: list[Callable[[], None]] = []
    runner = JobRunner({JobType.POLL: lambda job: ran.append(job.id)}, pending.append)
    http = TestClient(create_runner_app(runner))
    body = {"id": "j1", "type": "poll"}
    assert http.get("/jobs/j1").status_code == 404
    assert http.post("/jobs", json=body).status_code == 202
    assert http.post("/jobs", json=body).json() == {"status": "queued"}
    assert len(pending) == 1  # the duplicate was not queued
    pending.pop()()
    assert http.get("/jobs/j1").json() == {"status": "done"}
    http.post("/jobs", json=body)
    assert ran == ["j1"] and not pending
    assert http.post("/jobs", json={"id": "x", "type": "shell"}).status_code == 422


def test_a_failed_job_can_be_submitted_again() -> None:
    outcomes = iter([RuntimeError("boom"), None])
    pending: list[Callable[[], None]] = []

    def handler(_job: Job) -> None:
        error = next(outcomes)
        if error is not None:
            raise error

    runner = JobRunner({JobType.POLL: handler}, pending.append)
    runner.submit(Job(JobType.POLL, id="j"))
    pending.pop()()
    assert runner.status("j") == {"status": "failed", "error": "RuntimeError: boom"}
    runner.submit(Job(JobType.POLL, id="j"))
    pending.pop()()
    assert runner.status("j") == {"status": "done"}


def test_a_queued_poll_applies_the_release_gate(
    ctx: AppContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    gates: list[object] = []
    real = pipeline.poll

    def spy(c: AppContext, **kwargs: Any) -> Any:
        gates.append(kwargs.get("assessor"))
        return real(c, **kwargs)

    monkeypatch.setattr(pipeline, "poll", spy)
    pipeline.job_handlers(ctx)[JobType.POLL](Job(JobType.POLL))
    assert len(gates) == 1 and callable(gates[0])
    assert real(ctx).outcome == POLL_OK


# --- the sandbox client -------------------------------------------------------------------

CLEAN = {
    "compile": [],
    "lint": [],
    "types": [],
    "tests": {"status": "ok", "passed": ["t::a"], "failed": []},
}


class Gateway:
    """The Worker's sandbox gateway: each operation is pending once, then finished."""

    def __init__(self, results: dict[str, dict[str, Any]] | None = None) -> None:
        self.results = results or {}
        self.calls: list[tuple[str, str]] = []
        self.bodies: list[dict[str, Any]] = []
        self.polled: set[str] = set()

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.raw_path.decode()
        self.calls.append((request.method, path))
        if request.method in ("PUT", "DELETE"):
            return httpx.Response(200)
        if request.method == "POST":
            command = path.rsplit("/", 1)[1]
            self.bodies.append({"command": command, **json.loads(request.read())})
            return httpx.Response(202, json={"op": command})
        op = path.rsplit("/", 1)[1]
        if op not in self.polled:
            self.polled.add(op)
            return httpx.Response(202)
        default = {"install": {"ok": True}, "check": CLEAN}.get(op, {})
        body = {"stdout": f"noise\n{json.dumps(default)}", "stderr": "", "exitCode": 0}
        return httpx.Response(200, json=self.results.get(op, body))


def sandbox(gateway: Gateway, tmp_path: Path) -> CloudflareSandbox:
    return CloudflareSandbox(tmp_path / "work", client(gateway), sleep=lambda _: None)


def small_repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    (root / "app.py").write_text("x = 1\n", encoding="utf-8")
    return root


def test_a_patch_is_verified_through_the_gateway(tmp_path: Path) -> None:
    gateway = Gateway()
    box = sandbox(gateway, tmp_path)
    run = SandboxRun(box, small_repo(tmp_path), ("six==1.15.0",))
    result = run.verify({"app.py": ("x = 1\n", "x = 2\n")}, fixed_pins=("six==1.16.0",))
    run.close()
    box.close()
    assert result.level == L3 and result.method == "Cloudflare sandbox"
    installs = [b for b in gateway.bodies if b["command"] == "install"]
    assert [b["args"] for b in installs] == [["--pin", "six==1.15.0"], ["--pin", "six==1.16.0"]]
    assert {(b["command"], b["phase"]) for b in gateway.bodies} == {
        ("install", "install"),
        ("check", "run"),
    }
    # Two environments, each started fresh for its install and destroyed at the end.
    assert sum(path.endswith("fresh=1") for _, path in gateway.calls) == 2
    assert sum(method == "DELETE" for method, _ in gateway.calls) == 2


@pytest.mark.parametrize(
    "out", [{"exitCode": 124, "stdout": "", "stderr": ""}, {"error": "container lost"}]
)
def test_an_install_that_does_not_finish_is_l0(tmp_path: Path, out: dict[str, Any]) -> None:
    box = sandbox(Gateway({"install": out}), tmp_path)
    result = SandboxRun(box, small_repo(tmp_path)).verify({"app.py": ("x = 1\n", "x = 2\n")})
    assert result.level == L0 and "could-not-install" in result.notes[0]


def test_a_gateway_failure_is_a_sandbox_error(tmp_path: Path) -> None:
    box = CloudflareSandbox(tmp_path, client(lambda _: httpx.Response(500)))
    with pytest.raises(SandboxError):
        box.install(small_repo(tmp_path), "v")
    box.remove_volume("v")  # cleaning up never hides the run's own result


def test_a_lost_operation_ends_at_the_deadline(tmp_path: Path) -> None:
    def gateway(request: httpx.Request) -> httpx.Response:
        return httpx.Response(202, json={"op": "o"})

    now = iter(range(0, 10_000, 500))
    box = CloudflareSandbox(
        tmp_path, client(gateway), sleep=lambda _: None, clock=lambda: float(next(now))
    )
    assert box.install(small_repo(tmp_path), "v") == {"timeout": True}


def test_the_upload_holds_only_regular_project_files(tmp_path: Path) -> None:
    root = small_repo(tmp_path)
    (root / ".git").mkdir()
    (root / ".git" / "config").write_text("secret", encoding="utf-8")
    outside = tmp_path / "outside.txt"
    outside.write_text("host data", encoding="utf-8")
    with contextlib.suppress(OSError):  # Windows without developer mode
        (root / "link.txt").symlink_to(outside)
    with tarfile.open(fileobj=io.BytesIO(pack(root))) as archive:
        assert archive.getnames() == ["app.py"]


# --- retries lose no work -----------------------------------------------------------------


def test_a_failed_event_leaves_the_repo_for_the_retry(ctx: AppContext) -> None:
    class Flaky:
        def __init__(self) -> None:
            self.jobs: list[Job] = []
            self.down = True

        def publish(self, job: Job) -> None:
            if self.down and self.jobs:
                raise httpx.ConnectError("reset")
            self.jobs.append(job)

    queue = Flaky()
    ctx.queue = queue
    body = {
        "action": "created",
        "installation": {"id": 7},
        "repositories": [{"full_name": "octo/app"}],
    }
    event = Job(JobType.EVENT, {"event": "installation", "payload": body})
    handle = pipeline.job_handlers(ctx)[JobType.EVENT]
    with pytest.raises(httpx.ConnectError):
        handle(event)
    queue.down, queue.jobs = False, []
    handle(event)
    assert len(queue.jobs) == 3  # a catch-up run per SDK and per API source
    handle(event)
    assert len(queue.jobs) == 3  # already active: a redelivery queues nothing


@pytest.mark.parametrize(
    ("result", "retried"),
    [
        (PollResult(outcome="failed", errors=["pypi: down"]), True),
        (PollResult(outcome="partial", errors=["pypi: down"]), False),
        (RunResult(outcome="source-error", reason="502"), True),
        (RunResult(outcome="verified", delivery="delivery-failed", reason="403"), True),
        (RunResult(outcome="no-findings"), False),
    ],
)
def test_an_outside_failure_asks_for_a_retry(
    ctx: AppContext, monkeypatch: pytest.MonkeyPatch, result: Any, retried: bool
) -> None:
    monkeypatch.setattr(pipeline, "poll", lambda *a, **k: result)
    monkeypatch.setattr(pipeline, "run", lambda *a, **k: result)
    kind = JobType.POLL if isinstance(result, PollResult) else JobType.RUN
    handle = pipeline.job_handlers(ctx)[kind]
    job = Job(kind, {"repo": "o/r", "target": "openai@1.0"} if kind is JobType.RUN else {})
    if retried:
        with pytest.raises(pipeline.JobIncomplete):
            handle(job)
    else:
        handle(job)
