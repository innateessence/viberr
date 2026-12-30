# syntax=docker/dockerfile:1
FROM rhysd/actionlint:1.7.12@sha256:b1934ee5f1c509618f2508e6eb47ee0d3520686341fec936f3b79331f9315667 AS workflow-lint
FROM python:3.12.16-slim-bookworm@sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2 AS base
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_DISABLE_PIP_VERSION_CHECK=1 \
    HOME=/tmp XDG_CACHE_HOME=/tmp/cache RUFF_CACHE_DIR=/tmp/cache/ruff MYPY_CACHE_DIR=/tmp/cache/mypy
WORKDIR /app
RUN useradd --uid 10001 --create-home appuser
ENTRYPOINT ["python", "-m", "deploy.docker.entrypoint"]

FROM base AS dependency-source
WORKDIR /opt/dependencies
COPY requirements.in requirements.txt requirements-dev.in requirements-dev.txt ./
COPY viberr_executor/validation-requirements.in viberr_executor/validation-requirements.txt viberr_executor/
COPY deploy/docker/resolve_requirements.py ./

FROM dependency-source AS dependency-locks
RUN python resolve_requirements.py --output /locks
FROM scratch AS dependency-pins
COPY --from=dependency-locks /locks/ /

FROM dependency-source AS runtime-wheels
RUN python -m pip download --only-binary=:all: --no-deps -r requirements.txt -d /wheels

FROM runtime-wheels AS tools-wheels
RUN python -m pip download --only-binary=:all: --no-deps -r requirements-dev.txt -r viberr_executor/validation-requirements.txt -d /wheels
RUN --network=none python resolve_requirements.py --check /wheels

FROM base AS runtime-base
RUN --mount=type=bind,from=runtime-wheels,source=/opt/dependencies,target=/opt/dependencies \
    --mount=type=bind,from=runtime-wheels,source=/wheels,target=/wheels \
    --network=none python -m pip install --no-cache-dir --no-index --find-links=/wheels -r /opt/dependencies/requirements.txt

FROM runtime-base AS tools-base
COPY --from=workflow-lint /usr/local/bin/actionlint /usr/local/bin/actionlint
RUN apt-get update && apt-get install -y --no-install-recommends git postgresql-client ca-certificates shellcheck \
    && rm -rf /var/lib/apt/lists/*

FROM tools-base AS tools
RUN --mount=type=bind,from=tools-wheels,source=/opt/dependencies,target=/opt/dependencies \
    --mount=type=bind,from=tools-wheels,source=/wheels,target=/wheels \
    --network=none python -m pip install --no-cache-dir --no-index --find-links=/wheels \
        -r /opt/dependencies/viberr_executor/validation-requirements.txt -r /opt/dependencies/requirements-dev.txt \
    && python -m venv --copies /opt/packaging-python \
    && /opt/packaging-python/bin/python -m pip install --no-cache-dir --no-index --find-links=/wheels \
        -r /opt/dependencies/requirements-dev.txt -c /opt/dependencies/viberr_executor/validation-requirements.txt
COPY . /app
USER 10001:10001
CMD ["python", "manage.py", "check"]

FROM runtime-base AS application
COPY --exclude=deploy/docker/trial_builds --exclude=deploy/docker/automatic_checks_browser_fixture.py . /app
RUN --network=none python manage.py collectstatic --noinput --clear
USER 10001:10001
EXPOSE 8000
CMD ["python", "-m", "deploy.docker.application"]

FROM base AS runner-binaries
COPY deploy/docker/install_agents.py /opt/install_agents.py
RUN python /opt/install_agents.py
RUN codex --version && claude --version && opencode --version

FROM python:3.12.16-slim-bookworm@sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2 AS geminicli-qualification
ENV HOME=/tmp PYTHONDONTWRITEBYTECODE=1 AGY_CLI_DISABLE_AUTO_UPDATE=true
WORKDIR /opt/geminicli
COPY deploy/docker/install_agents.py deploy/docker/install_geminicli.py deploy/docker/
RUN python -m deploy.docker.install_geminicli install
COPY deploy/docker/geminicli_qualification.py /opt/geminicli_qualification.py
COPY viberr_executor/__init__.py viberr_executor/artifacts.py viberr_executor/contracts.py \
    viberr_executor/geminicli_task.py viberr_executor/private_review_task.py viberr_executor/
USER 10001:10001
RUN --network=none python -m deploy.docker.install_geminicli verify
WORKDIR /tmp
ENTRYPOINT ["python", "-I", "/opt/geminicli_qualification.py"]

FROM tools-base AS worker-base
LABEL io.viberr.role="worker-base"
RUN apt-get update && apt-get install -y --no-install-recommends postgresql-15 iptables procps \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --uid 1000 --create-home task \
    && useradd --uid 10002 --no-create-home testdatabase \
    && mkdir -p /work /home/task /input /secrets /control /test-database /opt/candidate /opt/validation /opt/executor
COPY --from=runner-binaries /usr/local/bin/codex /usr/local/bin/codex
COPY --from=runner-binaries /usr/local/bin/codex-code-mode-host /usr/local/bin/codex-code-mode-host
COPY --from=runner-binaries /usr/local/bin/claude /usr/local/bin/claude
COPY --from=runner-binaries /usr/local/bin/opencode /usr/local/bin/opencode
COPY requirements.txt /opt/validation/project-requirements.txt
RUN --mount=type=bind,from=tools-wheels,source=/opt/dependencies,target=/opt/dependencies \
    --mount=type=bind,from=tools-wheels,source=/wheels,target=/wheels \
    --network=none python -m pip install --no-cache-dir --no-index --find-links=/wheels \
        -r /opt/dependencies/viberr_executor/validation-requirements.txt \
    && python -m venv --copies /opt/application-python \
    && /opt/application-python/bin/python -m pip install --no-cache-dir --no-index --find-links=/wheels \
        -r /opt/validation/project-requirements.txt
COPY viberr_executor /opt/executor/viberr_executor
COPY viberr_runner /opt/executor/viberr_runner
RUN ln -s /opt/executor/viberr_executor /usr/local/lib/python3.12/site-packages/viberr_executor \
    && ln -s /opt/executor/viberr_runner /usr/local/lib/python3.12/site-packages/viberr_runner
WORKDIR /opt/executor
USER 0:0
ENTRYPOINT ["python", "-I", "-m", "viberr_executor.compact_worker"]

FROM python:3.12.16-slim-bookworm@sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2 AS runner
LABEL io.viberr.role="runner"
RUN apt-get update && apt-get install -y --no-install-recommends git gh ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --uid 10001 --create-home --home-dir /home/runner runner \
    && useradd --uid 1000 --no-create-home login \
    && mkdir -p /opt/executor /var/lib/viberr /logins /login-work
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 HOME=/tmp
COPY --from=runner-binaries /usr/local/bin/codex /usr/local/bin/codex
COPY --from=runner-binaries /usr/local/bin/codex-code-mode-host /usr/local/bin/codex-code-mode-host
COPY --from=runner-binaries /usr/local/bin/claude /usr/local/bin/claude
COPY --from=runner-binaries /usr/local/bin/opencode /usr/local/bin/opencode
COPY viberr_executor /opt/executor/viberr_executor
COPY viberr_runner /opt/executor/viberr_runner
RUN ln -s /opt/executor/viberr_executor /usr/local/lib/python3.12/site-packages/viberr_executor \
    && ln -s /opt/executor/viberr_runner /usr/local/lib/python3.12/site-packages/viberr_runner
WORKDIR /opt/executor
USER 0:0
ENTRYPOINT ["python", "-I", "-m", "viberr_runner.compact_connections"]
