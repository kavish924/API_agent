"""The two-phase sandbox on Cloudflare (spec 09 F9.3, F9.11).

Each environment ("volume") is its own container: it holds no secrets, has no Internet
access, and can reach PyPI only while phase 1 runs. The runner reaches it through the
Worker's sandbox gateway, a private hostname:

    PUT    /{box}/src[?fresh=1]   replace the source tree with a tar (fresh: new container)
    POST   /{box}/{command}       start `runner.py install|check|probe` -> {"op": id}
    GET    /{box}/ops/{id}        202 while it runs, then {"stdout", "stderr", "exitCode"}
    DELETE /{box}                 destroy the container

Starting and polling are separate so that no request outlives a proxy timeout.
"""

from __future__ import annotations

import io
import os
import tarfile
import time
import uuid
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import httpx

from guardian.common.log import get_logger
from guardian.sandbox.docker import (
    Checked,
    Limits,
    Sandbox,
    SandboxError,
    parse_check,
    parse_result,
)

log = get_logger(__name__)

SANDBOX_URL = "http://sandbox.internal"
SKIP = frozenset({".git", ".venv", "__pycache__"})
TIMED_OUT = (124, 137)  # what `timeout` exits with


def pack(src: Path) -> bytes:
    """`src` as a tar of regular files only: links are never followed or stored."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz", compresslevel=3) as archive:
        for folder, names, files in os.walk(src):
            names[:] = sorted(n for n in names if n not in SKIP)
            for name in sorted(files):
                path = Path(folder) / name
                if path.is_symlink() or not path.is_file():
                    continue
                info = tarfile.TarInfo(path.relative_to(src).as_posix())
                info.size, info.mode = path.stat().st_size, 0o644
                with path.open("rb") as data:
                    archive.addfile(info, data)
    return buffer.getvalue()


class CloudflareSandbox(Sandbox):
    method = "Cloudflare sandbox"

    def __init__(
        self,
        work_dir: Path,
        http: httpx.Client,
        limits: Limits | None = None,
        *,
        base_url: str = SANDBOX_URL,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        super().__init__(work_dir, limits)
        self._http = http
        self._base = base_url
        self._sleep = sleep
        self._clock = clock

    def ensure_ready(self) -> None:
        """Containers start on first use, so there is nothing to prepare."""

    def _call(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        try:
            response = self._http.request(method, f"{self._base}{path}", timeout=120.0, **kwargs)
            response.raise_for_status()
        except httpx.HTTPError as exc:
            raise SandboxError(f"sandbox gateway: {type(exc).__name__}: {exc}") from exc
        return response

    def _upload(self, src: Path, box: str, *, fresh: bool) -> None:
        params = {"fresh": "1"} if fresh else {}
        self._call("PUT", f"/{box}/src", content=pack(src), params=params)

    def _run(
        self, box: str, command: str, args: Sequence[str], timeout: int, phase: str
    ) -> dict[str, Any]:
        body = {
            "phase": phase,  # "install": PyPI is reachable; "run": nothing is
            "args": list(args),
            "timeout": timeout,
            "testTimeout": self.limits.test_seconds,
        }
        op = self._call("POST", f"/{box}/{command}", json=body).json()["op"]
        # The container enforces `timeout`; this deadline only covers a lost container.
        deadline = self._clock() + timeout + 120
        while True:
            response = self._call("GET", f"/{box}/ops/{op}")
            if response.status_code == 200:
                break
            if self._clock() > deadline:
                return {"timeout": True}
            self._sleep(2.0)
        out = response.json()
        if out.get("exitCode") in TIMED_OUT:
            return {"timeout": True}
        if "error" in out:
            return {"error": str(out["error"])[-1000:]}
        return parse_result(str(out.get("stdout", "")), str(out.get("stderr", "")))

    def install(self, src: Path, volume: str, pins: Sequence[str] = ()) -> dict[str, Any]:
        self._upload(src, volume, fresh=True)
        args = [part for pin in pins for part in ("--pin", pin)]
        return self._run(volume, "install", args, self.limits.install_seconds, "install")

    def check(self, src: Path, volume: str, files: Sequence[str]) -> Checked | dict[str, Any]:
        self._upload(src, volume, fresh=False)
        return parse_check(self._run(volume, "check", files, self.limits.check_seconds, "run"))

    def probe(self, phase: str, urls: Sequence[str]) -> dict[str, Any]:
        """Security canary: what a container in `phase` can reach and see (F9.11)."""
        box = f"gsbx-probe-{uuid.uuid4().hex[:6]}"
        try:
            return self._run(box, "probe", urls, 60, phase)
        finally:
            self.remove_volume(box)

    def remove_volume(self, volume: str) -> None:
        try:
            self._call("DELETE", f"/{volume}")
        except SandboxError as exc:  # the container stops by itself when left idle
            log.warning("sandbox not removed", extra={"fields": {"box": volume, "error": f"{exc}"}})
