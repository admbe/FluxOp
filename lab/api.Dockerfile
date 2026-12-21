# Flux lab API image (docs/DEV-LAB.md). Not a release artifact: production is a zip deploy to
# App Service by .gitea/workflows/deploy.yml, and nothing builds or promotes this image there.
#
# Python 3.12 with requirements.txt + requirements-dev.txt under constraints.txt, as CI installs them,
# plus pytest and watchfiles for the lab (in-pod test selection and uvicorn --reload).
FROM python:3.12-slim-bookworm

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app
COPY requirements.txt requirements-dev.txt constraints.txt ./
RUN pip install -r requirements.txt -r requirements-dev.txt -c constraints.txt \
 && pip install "pytest>=8,<9" "watchfiles>=1,<2"

# uid 1000 owns the tree so Tilt's live_update can write synced files into it.
RUN useradd --uid 1000 --create-home flux && mkdir -p /data && chown 1000:1000 /app /data
COPY --chown=1000:1000 . .
USER 1000

EXPOSE 8765
# Seed the synthetic estate into the pod's own DuckDB (emptyDir), then serve with reload on api/.
CMD ["sh", "-c", "python scripts/lab_seed.py || echo 'lab-seed: FAILED, serving whatever was stored'; exec python -m uvicorn api.main:app --host 0.0.0.0 --port 8765 --reload --reload-dir api --loop asyncio --ws none"]
