# syntax=docker/dockerfile:1
# QuantNeeti Public — container image.
# Build:  docker build -t quantlab .
# Run:    docker compose up -d

FROM python:3.11-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py wsgi.py gunicorn.conf.py ./
COPY api ./api
COPY config ./config
COPY core ./core
COPY data ./data
COPY workers ./workers
COPY scripts ./scripts
COPY services ./services
COPY quantlab ./quantlab
COPY templates ./templates
COPY static ./static

RUN mkdir -p instance cache \
    && useradd --system --uid 10001 --create-home quantlab \
    && chown -R quantlab:quantlab /app
USER quantlab

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=40s --retries=3 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/', timeout=4).status == 200 else 1)"

CMD ["gunicorn", "-c", "gunicorn.conf.py", "wsgi:app"]
