# crawler2 development/application image.
# Dependencies come from the pinned exports of uv.lock (requirements*.txt);
# regenerate them with `make requirements` after changing pyproject.toml.
FROM docker.io/library/python:3.12.11-slim-bookworm@sha256:519591d6871b7bc437060736b9f7456b8731f1499a57e22e6c285135ae657bf7 AS build

ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
RUN python -m venv /opt/venv
ENV PATH=/opt/venv/bin:$PATH

WORKDIR /src
COPY contracts/ contracts/
COPY requirements.txt requirements-dev.txt ./
ARG REQUIREMENTS=requirements-dev.txt
RUN pip install -r "${REQUIREMENTS}"

COPY pyproject.toml README.md ./
COPY crawler2/ crawler2/
RUN pip install --no-deps .

FROM docker.io/library/python:3.12.11-slim-bookworm@sha256:519591d6871b7bc437060736b9f7456b8731f1499a57e22e6c285135ae657bf7 AS runtime

ARG APP_UID=10001
# Ties a running image to a commit (`docker inspect`); the Makefile passes `git rev-parse`.
ARG GIT_REVISION=unknown
LABEL org.opencontainers.image.revision="${GIT_REVISION}" \
      org.opencontainers.image.title="crawler2-app" \
      org.opencontainers.image.source="https://github.com/Ultimate-Takedown/crawler2"
RUN groupadd --gid "${APP_UID}" crawler2 \
 && useradd --no-log-init --uid "${APP_UID}" --gid crawler2 --home-dir /app --shell /usr/sbin/nologin crawler2 \
 && install -d -o crawler2 -g crawler2 /app /var/lib/crawler2/scratch

COPY --from=build /opt/venv /opt/venv
COPY --chown=crawler2:crawler2 pyproject.toml /app/
COPY --chown=crawler2:crawler2 tests/ /app/tests/
COPY --chown=crawler2:crawler2 benchmarks/p2-storage/*.py /app/benchmarks/p2-storage/

ENV PATH=/opt/venv/bin:$PATH \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    CRAWLER2_SCRATCH_DIR=/var/lib/crawler2/scratch

WORKDIR /app
USER crawler2

HEALTHCHECK --interval=30s --timeout=20s --start-period=30s --retries=3 CMD ["crawler2-check"]
CMD ["sh", "-c", "crawler2-check --wait 180 && exec sleep infinity"]

# ---------------------------------------------------------------------------------------------
# Browser worker image (`--target browser`): the runtime image plus Chromium and its OS libraries,
# so `crawler2-worker --pool browser` runs in a container. The base `runtime` stage deliberately has
# no browser. Chromium's revision is fixed by the pinned Playwright version (1.62.0 -> rev 1234).
# Playwright starts Chromium with its own sandbox off (chromiumSandbox=false): the container (non-root
# user, read-only root, cap_drop ALL, no-new-privileges) is the isolation boundary, and all browser traffic
# goes through the in-process egress proxy. The browser writes its profile under /tmp: give the service a
# tmpfs of at least 512 MB (see docker-compose.yml, service worker-browser).
FROM runtime AS browser
USER root
ENV PLAYWRIGHT_BROWSERS_PATH=/opt/ms-playwright
RUN playwright install --with-deps chromium \
 && rm -rf /var/lib/apt/lists/* \
 && chmod -R a+rX /opt/ms-playwright
USER crawler2
