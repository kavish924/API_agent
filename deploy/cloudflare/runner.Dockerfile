# The runner container (spec 09 F9.3): the Python pipeline behind a small job service.
# Built with the repo root as context. `runner.Dockerfile.dockerignore` lets in only the
# package itself, so `.env`, local databases and git history can never be baked in.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1

WORKDIR /app
COPY pyproject.toml README.md ./
COPY guardian ./guardian
RUN pip install -q ".[postgres]" \
    && useradd --uid 10001 --create-home guardian \
    && mkdir /data && chown guardian:guardian /data

USER 10001
WORKDIR /data
EXPOSE 8080
CMD ["python", "-m", "guardian.cloud.runner"]
