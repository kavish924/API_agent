"""Cloudflare implementations of the pipeline's interfaces (spec 09 F9.2, F9.7, F9.19).

The runner container holds no Cloudflare credentials. Each adapter makes a plain HTTP
request to a private hostname; the Worker that started the container intercepts it and
does the work with its own bindings (R2, KV, Workflows). The hostnames resolve only
inside that container.
"""

from __future__ import annotations

from urllib.parse import quote

import httpx

from guardian.common.blobstore import check_key
from guardian.common.jobs import Job
from guardian.common.log import get_logger

BLOBS_URL = "http://blobs.internal"
CONTROL_URL = "http://control.internal"

log = get_logger(__name__)


class R2BlobStore:
    """`BlobStore` on R2, through the Worker's blob gateway."""

    def __init__(self, http: httpx.Client, base_url: str = BLOBS_URL) -> None:
        self._http = http
        self._base = base_url

    def _url(self, key: str) -> str:
        check_key(key)
        return f"{self._base}/{quote(key)}"

    def put(self, key: str, data: bytes) -> str:
        self._http.put(self._url(key), content=data).raise_for_status()
        return key

    def get(self, ref: str) -> bytes:
        response = self._http.get(self._url(ref))
        if response.status_code == 404:
            raise FileNotFoundError(ref)  # what the local store raises
        response.raise_for_status()
        return response.content

    def exists(self, ref: str) -> bool:
        response = self._http.head(self._url(ref))
        if response.status_code == 404:
            return False
        response.raise_for_status()
        return True


class WorkflowQueue:
    """`JobQueue` that starts one Workflow instance per job, keyed by the job ID."""

    def __init__(self, http: httpx.Client, base_url: str = CONTROL_URL) -> None:
        self._http = http
        self._base = base_url

    def publish(self, job: Job) -> None:
        body = {"id": job.id, "type": job.type.value, "payload": job.payload}
        self._http.post(f"{self._base}/jobs", json=body).raise_for_status()


class RemotePause:
    """The pause switch (F9.19). If it cannot be read, nothing is written to GitHub."""

    def __init__(self, http: httpx.Client, base_url: str = CONTROL_URL) -> None:
        self._http = http
        self._base = base_url

    def __call__(self) -> bool:
        try:
            response = self._http.get(f"{self._base}/paused")
            response.raise_for_status()
            paused = response.json()["paused"]
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
            log.error(
                "pause switch unreadable; treating as paused", extra={"fields": {"e": f"{exc}"}}
            )
            return True
        return paused is not False
