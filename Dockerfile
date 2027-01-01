FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1     PYTHONUNBUFFERED=1     PIP_NO_CACHE_DIR=1     BIND_HOST=127.0.0.1     BIND_PORT=8080

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY schemas ./schemas
COPY pilot/pilot_manager.py ./pilot/pilot_manager.py
COPY automation/automation_policy.py ./automation/automation_policy.py
COPY automation/automation_config.json ./automation/automation_config.json

RUN useradd --create-home --shell /usr/sbin/nologin appuser && mkdir -p /app/app_state && chown -R appuser:appuser /app/app_state
USER appuser

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=3s --start-period=10s --retries=3     CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/health', timeout=2).read()"

CMD ["uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", "8080", "--workers", "1", "--limit-concurrency", "32", "--timeout-keep-alive", "5"]
