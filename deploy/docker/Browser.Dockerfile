# syntax=docker/dockerfile:1
FROM mcr.microsoft.com/playwright/python:v1.66.1-noble@sha256:1d5f6a9023d01cfbde83df74ac04bd7993bdde2ca3533ae78d1d06db8a2bc9f2
RUN python -c 'import sys; assert sys.version_info[:2] == (3, 12)' \
    && python -m pip install --no-cache-dir playwright==1.65.2 greenlet==3.5.6
COPY deploy/docker/browser.py /opt/browser.py
COPY viberr_runner/browser_receipts.py /opt/browser_receipts.py
RUN python - <<'PY'
from pathlib import Path
import shutil
import site
package = Path(site.getsitepackages()[0]) / 'viberr_runner'
package.mkdir()
(package / '__init__.py').write_text('')
shutil.copyfile('/opt/browser_receipts.py', package / 'browser_receipts.py')
PY
ENV PYTHONDONTWRITEBYTECODE=1 HOME=/tmp PYTHONUNBUFFERED=1
USER 10001:10001
WORKDIR /tmp
ENTRYPOINT ["python", "-I", "/opt/browser.py"]
