# Sandbox image (spec 06): Python 3.12, checking tools in their own venv, a non-root user.
# Built locally by `guardian sandbox build`; repo code is never baked in.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1

RUN python -m venv /opt/tools \
    && /opt/tools/bin/pip install -q "mypy==2.4.*" "ruff==0.17.*" \
    && useradd --uid 10001 --create-home sandbox \
    && mkdir -p /venv /w /opt/guardian \
    && chown sandbox:sandbox /venv /w

COPY runner.py proxy.py /opt/guardian/

USER 10001
WORKDIR /w
