FROM python:3.13-slim AS build
RUN apt-get update && apt-get install -y --no-install-recommends gcc libc6-dev && rm -rf /var/lib/apt/lists/*
RUN python -m venv /venv
COPY requirements.txt .
RUN /venv/bin/pip install --no-cache-dir -r requirements.txt

FROM python:3.13-slim
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DATA_DIR=/data \
    HOME=/data \
    PATH=/venv/bin:$PATH
RUN apt-get update && apt-get install -y --no-install-recommends openssl && rm -rf /var/lib/apt/lists/*
COPY --from=build /venv /venv

WORKDIR /app
COPY app.py ps_bridge.py entrypoint.sh ./
COPY templates ./templates
COPY static ./static
RUN chmod +x entrypoint.sh && python -c "import os; os.environ['DATA_DIR'] = '/tmp/check'; import ps_bridge; assert ps_bridge.HAS_PYREMOTEPLAY, ps_bridge.PYREMOTEPLAY_ERROR"

EXPOSE 8443
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s CMD ["python", "-c", "import os,ssl,urllib.request as u; u.urlopen('https://127.0.0.1:%s/api/health' % os.environ.get('PORT', '8443'), timeout=4, context=ssl._create_unverified_context())"]
ENTRYPOINT ["/app/entrypoint.sh"]
