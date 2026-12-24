# syntax=docker/dockerfile:1
FROM python:3.11-slim

# Build deps for sentence-transformers / faster-whisper
RUN apt-get update && apt-get install -y --no-install-recommends \
      ffmpeg libsndfile1 git curl ca-certificates && rm -rf /var/lib/apt/lists/*

# Claude Code CLI — the claude-agent-sdk spawns `claude` as a subprocess for
# every turn (auth via CLAUDE_CODE_OAUTH_TOKEN). Without it the agent can't run.
RUN curl -fsSL https://deb.nodesource.com/setup_22.x | bash - \
    && apt-get install -y --no-install-recommends nodejs \
    && npm install -g @anthropic-ai/claude-code@2.1.355 \
    && claude --version \
    && rm -rf /var/lib/apt/lists/* /root/.npm

WORKDIR /app
# Dependency layer: keyed ONLY on requirements.txt, so a change that leaves the
# dependencies alone (a version bump included) keeps this layer and its ~5GB of
# CUDA wheels cached. requirements.txt is generated from uv.lock and holds every
# package, transitive ones included; --no-deps installs exactly that list, and
# pip check fails the build if the list is not complete and consistent.
# Never edit it by hand: the coach job in .github/workflows/ci.yml regenerates it
# and fails on a difference. Do not run `uv lock --check` or `uv sync --locked`
# here: a release bumps the version in pyproject.toml, not in uv.lock.
COPY requirements.txt ./
RUN --mount=type=cache,target=/root/.cache/pip \
    pip install --no-deps -r requirements.txt \
    && pip check

COPY . /app
# Install the local package itself (editable). Its dependencies are installed
# above, so --no-deps keeps this layer small.
RUN pip install -e . --no-deps
ENV PYTHONPATH=/app

# Version of the release, given by .github/workflows/coach-images.yml. Last on purpose: an
# argument above the dependency layer would rebuild it, and every host download it, per release.
ARG COACH_VERSION=0.0.0
ARG COACH_REVISION
ENV COACH_VERSION="${COACH_VERSION}"
LABEL org.opencontainers.image.version="${COACH_VERSION}" \
      org.opencontainers.image.revision="${COACH_REVISION}" \
      org.opencontainers.image.source="https://github.com/ironforce365/painforwisdom"
