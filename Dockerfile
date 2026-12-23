FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    DATABASE_PATH=/data/serialhub.db

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app

RUN groupadd --system --gid 1000 serialhub \
    && useradd --system --uid 1000 --gid serialhub --home-dir /app --shell /usr/sbin/nologin serialhub \
    && mkdir -p /data \
    && chown -R serialhub:serialhub /app /data

USER serialhub

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=3)" || exit 1

# X-Forwarded-* are trusted only from 127.0.0.1 by default (uvicorn).
# Behind a reverse proxy in another container set FORWARDED_ALLOW_IPS to its address.
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
