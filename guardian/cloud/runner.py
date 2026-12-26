"""The runner service inside the Cloudflare container (spec 09 F9.3, F9.4).

A Workflow submits a job, then polls its status in short steps, so a long run needs no
long request. Jobs run one at a time on a single thread. Submitting an ID that is
already known is a no-op unless that attempt failed. State is in memory: if the
container is replaced the ID is unknown, and the Workflow submits it again.
"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from threading import Lock
from typing import Any

from fastapi import FastAPI, Response
from pydantic import BaseModel, Field

from guardian import pipeline
from guardian.common import db
from guardian.common.config import get_settings
from guardian.common.context import build_context
from guardian.common.jobs import Handler, Job, JobType
from guardian.common.log import configure_logging, get_logger

PORT = 8080
KEEP = 1000  # finished jobs remembered

log = get_logger(__name__)


class JobRequest(BaseModel):
    id: str = Field(min_length=1, max_length=100)
    type: JobType
    payload: dict[str, Any] = Field(default_factory=dict)


class JobRunner:
    def __init__(
        self,
        handlers: Mapping[JobType, Handler],
        submit: Callable[[Callable[[], None]], object] | None = None,
    ) -> None:
        self._handlers = handlers
        self._submit = submit or ThreadPoolExecutor(max_workers=1).submit
        self._jobs: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._lock = Lock()

    def submit(self, job: Job) -> dict[str, Any]:
        with self._lock:
            known = self._jobs.get(job.id)
            if known is not None and known["status"] != "failed":
                return dict(known)
            self._jobs[job.id] = {"status": "queued"}
            self._forget_old()
        self._submit(lambda: self._run(job))
        return {"status": "queued"}

    def status(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            known = self._jobs.get(job_id)
            return dict(known) if known is not None else None

    def _set(self, job_id: str, value: dict[str, Any]) -> None:
        with self._lock:
            self._jobs[job_id] = value

    def _forget_old(self) -> None:
        excess = len(self._jobs) - KEEP
        if excess > 0:
            done = [k for k, v in self._jobs.items() if v["status"] in ("done", "failed")]
            for key in done[:excess]:
                del self._jobs[key]

    def _run(self, job: Job) -> None:
        self._set(job.id, {"status": "running"})
        try:
            self._handlers[job.type](job)
        except Exception as exc:  # reported to the Workflow, which decides on a retry
            log.exception("job failed", extra={"fields": {"job": job.id, "type": job.type.value}})
            self._set(job.id, {"status": "failed", "error": f"{type(exc).__name__}: {exc}"[:500]})
        else:
            self._set(job.id, {"status": "done"})


def create_runner_app(runner: JobRunner) -> FastAPI:
    app = FastAPI(title="API Change Guardian runner", docs_url=None, redoc_url=None)

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/jobs", status_code=202)
    def submit(request: JobRequest) -> dict[str, Any]:
        return runner.submit(Job(request.type, request.payload, request.id))

    @app.get("/jobs/{job_id}")
    def status(job_id: str, response: Response) -> dict[str, Any]:
        known = runner.status(job_id)
        if known is None:
            response.status_code = 404
            return {"status": "unknown"}
        return known

    return app


def main() -> None:
    import uvicorn

    settings = get_settings()
    configure_logging(settings.log_level)
    # One runner exists at a time, so migrating at start cannot race (F9.6).
    db.upgrade(settings.database_url)
    ctx = build_context(settings)
    app = create_runner_app(JobRunner(pipeline.job_handlers(ctx)))
    uvicorn.run(app, host="0.0.0.0", port=PORT, log_config=None)  # noqa: S104 - container only


if __name__ == "__main__":
    main()
