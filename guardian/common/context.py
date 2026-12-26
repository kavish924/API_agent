"""Application context: the explicit set of dependencies every pipeline stage receives.

Stages take a context instead of reaching for globals, so the same code runs from the
CLI, from tests and from the Cloudflare runner with different implementations.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass

import httpx
from sqlalchemy import Engine

from guardian.cloud.adapters import R2BlobStore, RemotePause, WorkflowQueue
from guardian.common.blobstore import BlobStore, LocalBlobStore
from guardian.common.config import Settings, get_settings
from guardian.common.db import SessionFactory, make_engine, make_session_factory
from guardian.common.gemini import GeminiProvider
from guardian.common.jobs import InProcessQueue, JobQueue
from guardian.common.llm import LLMClient, LLMProvider, Pricing, UnconfiguredProvider
from guardian.github_app.client import AppCredentials, GitHubApp


@dataclass
class AppContext:
    settings: Settings
    engine: Engine
    sessions: SessionFactory
    blobs: BlobStore
    queue: JobQueue
    llm: LLMClient
    http: httpx.Client
    # A callable, not a bool, so a deployed worker can read a runtime switch (spec 09).
    is_paused: Callable[[], bool]
    # Used for retry backoff; tests replace it so they never really wait.
    sleep: Callable[[float], None] = time.sleep
    # The GitHub App (spec 07); None until GUARDIAN_GITHUB_APP_ID and the key are set.
    github: GitHubApp | None = None


DEFAULT_MODELS = {"gemini": "gemini-3.8-flash"}


def _provider_from_settings(settings: Settings, http: httpx.Client) -> LLMProvider:
    if settings.llm_provider in ("", "none"):
        return UnconfiguredProvider()
    if settings.llm_provider == "gemini":
        if settings.gemini_api_key is None:
            raise ValueError(
                "GUARDIAN_LLM_PROVIDER=gemini needs GUARDIAN_GEMINI_API_KEY (or GEMINI_API_KEY)."
            )
        return GeminiProvider(settings.gemini_api_key.get_secret_value(), http)
    raise NotImplementedError(f"LLM provider {settings.llm_provider!r} is not implemented.")


def build_context(
    settings: Settings | None = None,
    *,
    provider: LLMProvider | None = None,
    queue: JobQueue | None = None,
    blobs: BlobStore | None = None,
    http: httpx.Client | None = None,
    sleep: Callable[[float], None] = time.sleep,
    github: GitHubApp | None = None,
) -> AppContext:
    settings = settings or get_settings()
    client = http or httpx.Client(timeout=30.0, follow_redirects=True)
    if github is None and settings.github_app_id and settings.github_private_key:
        credentials = AppCredentials(
            settings.github_app_id, settings.github_private_key.get_secret_value()
        )
        github = GitHubApp(client, credentials, sleep=sleep)
    remote_pause: RemotePause | None = None
    if settings.runtime == "cloudflare":
        blobs = blobs or R2BlobStore(client)
        queue = queue or WorkflowQueue(client)
        remote_pause = RemotePause(client)
    engine = make_engine(settings.database_url)
    sessions = make_session_factory(engine)
    model = settings.llm_model or DEFAULT_MODELS.get(settings.llm_provider, "unset")
    pricing = {model: Pricing(settings.llm_price_in_per_mtok, settings.llm_price_out_per_mtok)}
    return AppContext(
        settings=settings,
        engine=engine,
        sessions=sessions,
        blobs=blobs or LocalBlobStore(settings.blob_dir),
        queue=queue or InProcessQueue(),
        llm=LLMClient(
            provider=provider or _provider_from_settings(settings, client),
            sessions=sessions,
            default_model=model,
            pricing=pricing,
        ),
        http=client,
        is_paused=lambda: settings.paused or (remote_pause is not None and remote_pause()),
        sleep=sleep,
        github=github,
    )
