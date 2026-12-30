# syntax=docker/dockerfile:1
FROM python:3.12.16-slim-bookworm@sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2 AS python
FROM postgres:17@sha256:00bac32e99d4924150fa2a55aa5ae7ef0cea493b04f9484af55219ca20152a57
COPY --from=python /usr/local /usr/local
RUN ldconfig && python3.12 -I -c 'import hashlib, json, ssl, tarfile, tempfile'
COPY --exclude=docker/trial_builds --exclude=docker/automatic_checks_browser_fixture.py deploy /usr/local/lib/python3.12/site-packages/deploy
WORKDIR /tmp
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 HOME=/tmp
ENTRYPOINT ["python3.12", "-I", "-m", "deploy.docker.backup"]
