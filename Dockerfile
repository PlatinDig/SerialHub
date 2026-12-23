# --- Builder: install Python dependencies into an isolated virtualenv ---
FROM python:3.12-alpine AS builder

ENV PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

RUN apk add --no-cache build-base libffi-dev \
    && python -m venv /opt/venv

ENV PATH="/opt/venv/bin:$PATH"

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt \
    && (pip uninstall -y pip setuptools wheel || true)

# --- Runtime: minimal image without pip, build tools or package caches ---
FROM python:3.12-alpine AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/opt/venv/bin:$PATH" \
    DATABASE_PATH=/data/serialhub.db

# Apply Alpine security updates and remove pip/ensurepip from the runtime.
RUN apk upgrade --no-cache \
    && rm -rf /usr/local/lib/python3.12/site-packages/pip* \
       /usr/local/lib/python3.12/ensurepip \
       /usr/local/bin/pip /usr/local/bin/pip3 /usr/local/bin/pip3.12 \
    && addgroup -S -g 1000 serialhub \
    && adduser -S -D -H -u 1000 -G serialhub -h /app -s /sbin/nologin serialhub \
    && mkdir -p /data \
    && chown -R serialhub:serialhub /data

WORKDIR /app

COPY --from=builder /opt/venv /opt/venv
COPY --chown=serialhub:serialhub app ./app

USER serialhub

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD ["/opt/venv/bin/python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=3)"]

STOPSIGNAL SIGTERM

# X-Forwarded-* are trusted only from 127.0.0.1 by default (uvicorn).
# Behind a reverse proxy in another container set FORWARDED_ALLOW_IPS to its address.
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
