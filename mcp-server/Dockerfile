# mcp-server image. Built with podman locally (docs/deploy.md section
# 4.1) and kaniko in CI (section 7).

# -- base image --
# PLACEHOLDER: replace the default with the firm's internal registry
# path, or override per build:
#   podman build --build-arg BASE_IMAGE=<registry>/python:3.12-slim ...
# The CI pipeline passes it from the BASE_IMAGE variable so the value
# lives in ONE place per environment.
#
# 3.12 is what .python-version pins; whatever image this resolves to
# must carry that interpreter, because UV_PYTHON_DOWNLOADS below
# forbids fetching a different one.
ARG BASE_IMAGE=registry.internal.example.com/python:3.12-slim
FROM ${BASE_IMAGE}

# build as root explicitly. Several bases an internal registry serves
# -- UBI python runtime images in particular -- declare a non-root USER
# of their own, and then installing packages or writing /etc/passwd
# below fails with permission denied. Harmless where the base is
# already root. The final USER further down is what the container runs
# as; this only covers the build.
USER root

# uv, pinned so builds are reproducible end to end.
#
# On a restricted network this pip call needs the firm's internal PyPI
# mirror, so it is a build arg:
#   podman build --build-arg PIP_INDEX_URL=https://<mirror>/simple ...
# Empty is safe -- pip ignores an empty PIP_INDEX_URL and uses its
# default -- so the arg costs nothing when PyPI is reachable.
#
# The `uv sync` runs further down need NO index configuration: with
# --frozen, uv fetches the exact URLs recorded in uv.lock. If that
# lockfile was generated against an internal index, those URLs already
# point there. That is also why uv.lock must be generated INSIDE the
# network it will be built in -- a lock full of files.pythonhosted.org
# URLs is unusable where PyPI is blocked.
ARG PIP_INDEX_URL=
RUN pip install --no-cache-dir uv==0.8.17

# non-root from the start; /app created up front so COPY --chown never
# has to rewrite ownership of a large tree.
#
# The account is written straight into /etc/passwd rather than created
# with useradd, because useradd is NOT present on every base an
# internal registry might serve under a python:3.12 tag -- UBI runtime
# and minimal images drop shadow-utils, and alpine ships busybox
# adduser instead. Appending two lines needs no package and works on
# all of them. The getent guard skips the append when the base already
# defines uid 1000; UBI images commonly define 1001 instead, so on
# those the append DOES run and creates uid 1000.
#
# HOME is set explicitly: a numeric USER with no home directory leaves
# it unset, and uv then has nowhere to put its cache.
RUN mkdir -p /app /home/app \
    && if ! getent passwd 1000 > /dev/null 2>&1; then \
         printf 'app:x:1000:1000:app:/home/app:/sbin/nologin\n' >> /etc/passwd; \
         printf 'app:x:1000:\n' >> /etc/group; \
       fi \
    && chown -R 1000:1000 /app /home/app
ENV HOME=/home/app
# numeric, not the name: where the base already defines uid 1000 the
# guard above does not fire and that uid may be called something else,
# so `USER app` would fail to resolve. Every COPY --chown below is
# numeric for the same reason.
USER 1000:1000
WORKDIR /app

# UV_PYTHON names the interpreter explicitly. Some bases carry several
# (UBI commonly has a system python3 alongside the app-root one), and
# without this uv can pick one the project was not verified against.
#
# It is an ARG, not a literal, because it has to track BASE_IMAGE: two
# hardcoded versions that must agree is a trap, so a build that moves
# to a 3.13 base passes both args together.
#
# It does NOT override project.requires-python, and cannot rescue a
# pyproject.toml that excludes the image's interpreter. If you see
#
#   error: The requested interpreter resolved to Python 3.12.x, which
#   is incompatible with the project's Python requirement
#
# then requires-python is the thing to fix, not this. This project
# declares >=3.10 on purpose.
#
# UV_PYTHON_DOWNLOADS=never keeps the failure loud: uv must use the
# base image's interpreter, never quietly fetch a second one.
ARG PYTHON_VERSION=3.12
ENV UV_PYTHON_DOWNLOADS=never \
    UV_PYTHON=${PYTHON_VERSION}

# dependency layer first: manifests only, so source edits do not
# re-install dependencies. --no-install-project skips the package
# itself (its source is not in the layer yet).
COPY --chown=1000:1000 pyproject.toml uv.lock ./
RUN uv sync --frozen --no-install-project --no-dev

# project layer: source + baked-in docs (PDFs and the config JSONs;
# see docs/deploy.md section 3 on what docs/ contains per build
# context). Parquet data is NOT baked -- the entry point stages it at
# container start (parquet_staging.py; docs/P0.md section 11.9).
COPY --chown=1000:1000 src/ ./src/
COPY --chown=1000:1000 docs/ ./docs/
RUN uv sync --frozen --no-dev

COPY --chown=1000:1000 docker-entrypoint.sh ./
# explicit chmod rather than relying on the mode git recorded: a
# checkout can lose the bit. Safe as uid 1000 -- the COPY above makes
# it the owner. Not COPY --chmod, which needs BuildKit and is patchy
# in kaniko.
RUN chmod +x docker-entrypoint.sh

# no .env is ever copied in; configuration arrives from the pod spec.
# MCP_DOCS_DIR and MCP_DB_PATH default relative to the server module, so
# they resolve correctly whatever the cwd -- but the chart sets
# MCP_DB_PATH onto the /duckdb emptyDir so the cache is not written into
# the image layer.

EXPOSE 8000

# the entry point stages the parquet data, then execs the server.
# --no-sync lives inside it: the environment was built above and
# container start must not re-resolve or write to it.
ENTRYPOINT ["./docker-entrypoint.sh"]
