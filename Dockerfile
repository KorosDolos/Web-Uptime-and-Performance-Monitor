FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

COPY requirements.txt .
RUN pip install -r requirements.txt

COPY monitor ./monitor
COPY dashboard ./dashboard
COPY .streamlit ./.streamlit
COPY config ./config

RUN useradd --create-home --uid 10001 app && chown -R app:app /app
USER app

EXPOSE 8000 8501

# Default process = the monitor. The dashboard overrides `command` in docker-compose.yml.
CMD ["python", "-m", "monitor.main"]
