FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/srv/notam/src \
    NOTAM_BIND_ADDR=0.0.0.0 \
    NOTAM_LISTEN_PORT=18323 \
    NOTAM_STATE_DIR=/srv/notam/state \
    NOTAM_LEDGER_DB=/srv/notam/state/notam_ledger.db \
    NOTAM_CFG_ROOT=/srv/notam/configs

WORKDIR /srv/notam

COPY pyproject.toml requirements.txt README.md ./
COPY configs ./configs
COPY docs ./docs
COPY sample_data ./sample_data
COPY src ./src
COPY tests ./tests

RUN mkdir -p /srv/notam/state

EXPOSE 18323

HEALTHCHECK --interval=15s --timeout=5s --start-period=5s --retries=3 \
  CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:18323/healthz', timeout=3)"

CMD ["python3", "-m", "airline_notam_index.console_entry", "listen", "--host", "0.0.0.0", "--port", "18323"]
