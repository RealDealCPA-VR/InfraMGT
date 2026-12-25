FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

RUN useradd --system --uid 10001 --shell /usr/sbin/nologin inframgt \
    && mkdir -p /app /data /etc/inframgt \
    && chown inframgt:inframgt /data

WORKDIR /app

COPY --chown=root:root inframgt/ ./inframgt/
COPY --chown=root:root web/ ./web/
COPY --chown=root:root collector.py pyproject.toml LICENSE README.md ./

RUN chmod -R a+rX /app

USER inframgt

EXPOSE 8787

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8787/api/v1/health', timeout=3).close()"]

ENTRYPOINT ["python", "-m", "inframgt"]
CMD ["--config", "/etc/inframgt/config.json", "--host", "0.0.0.0", "--port", "8787"]
