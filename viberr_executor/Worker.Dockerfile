# syntax=docker/dockerfile:1
ARG RUNTIME_IMAGE=viberr-worker-base:local
FROM ${RUNTIME_IMAGE}
LABEL io.viberr.role="worker"
USER 0:0
ENV PLAYWRIGHT_BROWSERS_PATH=/opt/playwright
RUN (getent passwd 10002 >/dev/null || useradd --uid 10002 --no-create-home testdatabase) \
    && apt-get update && apt-get install -y --no-install-recommends libatomic1 \
    && python -m pip install --no-cache-dir playwright==1.65.2 greenlet==3.5.6 \
    && python -m playwright install --with-deps chromium \
    && rm -rf /var/lib/apt/lists/* \
    && mkdir -p /browser-services \
    && chmod 0711 /browser-services
RUN rmdir /work && mkdir /workspace && ln -s /workspace/source /work
COPY viberr_executor /opt/executor/viberr_executor
COPY viberr_runner /opt/executor/viberr_runner
RUN ln -sfn /opt/executor/viberr_executor /usr/local/lib/python3.12/site-packages/viberr_executor \
    && ln -sfn /opt/executor/viberr_runner /usr/local/lib/python3.12/site-packages/viberr_runner \
    && python -I -m viberr_executor.browser_fixture
WORKDIR /opt/executor
ENTRYPOINT ["python", "-I", "-m", "viberr_executor.compact_worker"]
