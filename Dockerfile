FROM python:3.13-alpine

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=8099 \
    CONFIG_DIR=/config

COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt && rm /tmp/requirements.txt \
 && adduser -D -H -u 1000 dashboard \
 && mkdir -p /config && chown dashboard:dashboard /config

WORKDIR /app
COPY app/ /app/

USER 1000:1000
EXPOSE 8099
VOLUME /config

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD python -c "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:%s/healthz' % os.environ.get('PORT', '8099'), timeout=4)" || exit 1

CMD ["python", "/app/server.py"]
