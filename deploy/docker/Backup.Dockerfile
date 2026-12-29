# syntax=docker/dockerfile:1
FROM python:3.12.12-slim-bookworm@sha256:593bd06efe90efa80dc4eee3948be7c0fde4134606dd40d8dd8dbcade98e669c AS python
FROM postgres:17@sha256:00bac32e99d4924150fa2a55aa5ae7ef0cea493b04f9484af55219ca20152a57
COPY --from=python /usr/local /usr/local
RUN ldconfig && python3.12 -I -c 'import hashlib, json, ssl, tarfile, tempfile'
COPY deploy /usr/local/lib/python3.12/site-packages/deploy
WORKDIR /tmp
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 HOME=/tmp
ENTRYPOINT ["python3.12", "-I", "-m", "deploy.docker.backup"]
