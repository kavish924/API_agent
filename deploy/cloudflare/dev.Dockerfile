# Runs both Workers with `cf dev` on Linux. Cloudflare's local container support does not
# work on native Windows, so `dev.compose.yaml` runs it in here.
# Context: the repo root, filtered by dev.Dockerfile.dockerignore.
FROM node:24-trixie-slim

RUN apt-get update -q && apt-get install -yq --no-install-recommends ca-certificates curl \
    && rm -rf /var/lib/apt/lists/*
COPY --from=docker:29-cli /usr/local/bin/docker /usr/local/bin/docker
COPY --from=docker:29-cli /usr/local/libexec/docker/cli-plugins/docker-buildx /usr/local/libexec/docker/cli-plugins/docker-buildx

WORKDIR /repo/deploy/cloudflare
COPY deploy/cloudflare/package.json deploy/cloudflare/package-lock.json ./
COPY deploy/cloudflare/webhook/package.json webhook/
COPY deploy/cloudflare/worker/package.json worker/
RUN npm ci --no-fund --no-audit
COPY . /repo
# The worker starts first, so the webhook's service binding finds it.
CMD ["sh", "-c", "(cd worker && npx cf dev -- --host 0.0.0.0 --port 8788 --strictPort) & until curl -so /dev/null http://localhost:8788/; do sleep 1; done; cd webhook && exec npx cf dev -- --host 0.0.0.0 --port 8787 --strictPort"]
