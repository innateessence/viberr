# syntax=docker/dockerfile:1
ARG SOURCE_IMAGE
ARG WORKER_IMAGE
ARG TOOLS_IMAGE
FROM ${SOURCE_IMAGE} AS source
FROM ${TOOLS_IMAGE} AS tools
FROM ${WORKER_IMAGE}
COPY --from=tools /usr/local/bin/actionlint /usr/local/bin/actionlint
COPY --from=tools /opt/packaging-python /opt/packaging-python
COPY viberr_runner /opt/executor/viberr_runner
COPY --exclude=docker/trial_builds --exclude=docker/automatic_checks_browser_fixture.py deploy /opt/executor/deploy
COPY deploy/docker/test_distributions.py /opt/validation/distribution_checks.py
COPY .github/actionlint.yaml /opt/validation/actionlint.yaml
COPY --from=source / /input-source
RUN chmod 0700 /input-source
ENTRYPOINT ["python", "-m", "deploy.docker.packaging_job"]
