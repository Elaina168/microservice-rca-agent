FROM public.ecr.aws/docker/library/python:3.13-slim-bookworm

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 RCA_RUNS_DIR=/var/lib/rca/runs
WORKDIR /srv/rca
COPY pyproject.toml ./
COPY app ./app
COPY eval ./eval
COPY entrypoint.sh ./
RUN pip install --no-cache-dir '.[postgres]' && mkdir -p "$RCA_RUNS_DIR" && chown -R 10001:10001 /var/lib/rca
USER 10001:10001

ENTRYPOINT ["/bin/sh", "/srv/rca/entrypoint.sh"]
CMD ["uvicorn", "app.api.app:app", "--host", "0.0.0.0", "--port", "8000"]
