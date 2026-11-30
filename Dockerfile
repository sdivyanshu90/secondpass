FROM python:3.14.10-slim@sha256:f57c4c23b985d95deea5bc5249e2f9c8a512b4cc9d5d3fd31900cbd2f5f0a604 AS python-base

FROM python-base AS builder
WORKDIR /build
COPY requirements.lock .
RUN pip wheel --disable-pip-version-check --no-cache-dir --only-binary=:all: --wheel-dir /wheels -r requirements.lock
COPY pyproject.toml README.md LICENSE NOTICE ./
COPY secondpass ./secondpass
RUN SOURCE_DATE_EPOCH=315532800 pip wheel --disable-pip-version-check --no-cache-dir --no-deps --wheel-dir /wheels .

FROM python-base
WORKDIR /app
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 SECONDPASS_DB=/data/workspace.sqlite3
RUN --mount=from=builder,source=/wheels,target=/wheels \
    pip install --no-cache-dir --no-index /wheels/*.whl && pip check && \
    groupadd --gid 10001 workbench && \
    useradd --uid 10001 --gid workbench --no-create-home --home-dir /data workbench && \
    install -d -m 0700 -o workbench -g workbench /data
USER workbench:workbench
EXPOSE 8040
CMD ["secondpass", "serve", "--host", "0.0.0.0"]
