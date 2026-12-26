#!/bin/sh
# Runs tests/test_sandbox.py inside the local runner container, against real sandbox
# containers. Start dev.compose.yaml and trigger any job first, so a runner exists.
set -eu
cd "$(dirname "$0")/../.."
dev() { docker compose -f deploy/cloudflare/dev.compose.yaml exec -T dev "$@"; }
runner=$(dev docker ps --format '{{.Names}}' | tr -d '\r' | grep -- '-Runner-' | grep -v -- '-proxy$')
dev docker exec "$runner" python -m venv --system-site-packages /tmp/t
dev docker exec "$runner" /tmp/t/bin/pip install -q pytest
dev docker exec "$runner" mkdir -p /tmp/s
dev docker exec -i "$runner" sh -c 'cat > /tmp/s/test_sandbox.py' < tests/test_sandbox.py
dev docker exec -w /tmp/s -e GUARDIAN_DOCKER_TESTS=cloudflare "$runner" \
    /tmp/t/bin/python -m pytest -p no:cacheprovider --durations=5 -q test_sandbox.py
